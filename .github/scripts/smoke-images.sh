#!/usr/bin/env bash
# Builds the deploy images and checks how they start (CI `images` job; runs locally too).
# Usage: .github/scripts/smoke-images.sh   (from the repo root, Docker running)
set -euo pipefail
# Git Bash (Windows) would rewrite container paths like /etc/ssl/...; no effect on Linux.
export MSYS_NO_PATHCONV=1

API_IMAGE=po-agent-api:ci
WEB_IMAGE=po-agent-web:ci
LEAK=pw-SHOULD-NOT-LEAK

fail() { echo "FAIL: $*" >&2; exit 1; }
cleanup() { docker rm -f po-smoke-api po-smoke-worker po-smoke-web >/dev/null 2>&1 || true; }
trap cleanup EXIT

wait_log() { # container pattern -> waits up to 10 s for the pattern in its logs
  for _ in $(seq 1 20); do
    docker logs "$1" 2>&1 | grep -q "$2" && return 0
    sleep 0.5
  done
  return 1
}

wait_http() { # url -> waits up to 30 s for any HTTP answer
  for _ in $(seq 1 30); do
    curl -s -o /dev/null "$1" && return 0
    sleep 1
  done
  fail "no answer from $1"
}

echo "::group::build api"
docker build -t "$API_IMAGE" apps/api
echo "::endgroup::"

# Any real CA certificate works for the settings check (no DB connection is opened).
CA_PEM=$(docker run --rm --entrypoint cat "$API_IMAGE" /etc/ssl/certs/ISRG_Root_X1.pem)
CLOUD_BASE_ENV=(
  -e APP_ENV=dev
  -e "DATABASE_URL=postgresql://u:${LEAK}@db.invalid:5432/postgres?sslmode=require"
  -e "DATABASE_CA_CERT=${CA_PEM}"
  -e SUPABASE_URL=https://example.supabase.co
  -e WEB_ORIGIN=https://web.example.com
)
# The API's upload settings, required outside local (M1 PR 13, D8); the worker ignores them.
CLOUD_ENV=(
  "${CLOUD_BASE_ENV[@]}"
  -e EXTRACTION_DAILY_LIMIT_PER_ORG=200
  -e SUPABASE_PUBLISHABLE_KEY=sb_publishable_smoke-placeholder
)

echo "--- api image: contents"
docker run --rm --entrypoint sh "$API_IMAGE" -c '
  test "$(id -u)" != 0 || { echo "runs as root"; exit 1; }
  test "$APP_ENV" = prod || { echo "APP_ENV default must be prod"; exit 1; }
  test "$OTEL_SDK_DISABLED" = true || { echo "OTEL_SDK_DISABLED must be true"; exit 1; }
  for p in /app/tools /app/tests /app/evals /app/.env /app/app/.env; do
    test ! -e "$p" || { echo "unexpected $p"; exit 1; }
  done
  python - <<PY
import importlib.util as u
for mod in ("opentelemetry.sdk", "fastapi_cli", "pytest", "reportlab"):
    assert u.find_spec(mod) is None, f"{mod} must not be installed"
# XLSX parsing (ADR 0012): openpyxl must parse through defusedxml, never lxml; no pandas.
for mod in ("lxml", "pandas", "numpy"):
    assert u.find_spec(mod) is None, f"{mod} must not be installed"
import defusedxml
import openpyxl.xml
assert openpyxl.xml.DEFUSEDXML is True, "openpyxl must use defusedxml"
assert openpyxl.xml.LXML is False, "openpyxl must not use lxml"
# The entry points openpyxl really calls (iterparse, fromstring) come from defusedxml.
from app.extraction.inputs.xlsx import xml_is_hardened
assert xml_is_hardened(), "XML parsing must be hardened"
PY
' || fail "api image contents"

echo "--- api image: refuses to start without settings"
if docker run --rm "$API_IMAGE" >/tmp/api-nosettings.log 2>&1; then
  fail "api started without settings"
fi
grep -q "missing required settings" /tmp/api-nosettings.log || fail "unexpected startup error"

echo "--- api image: refuses APP_ENV empty or local (would turn off TLS and docs hiding)"
for value in "" local; do
  if docker run --rm "${CLOUD_ENV[@]}" -e "APP_ENV=${value}" "$API_IMAGE" >/tmp/api-local.log 2>&1; then
    fail "api started with APP_ENV='${value}'"
  fi
  grep -q "APP_ENV must be dev or prod in a deployed image" /tmp/api-local.log \
    || fail "unexpected error for APP_ENV='${value}'"
done


echo "--- api image: refuses to start without its upload settings (M1 PR 13, D8), names only"
expect_upload_refusal() { # missing_variable -- the other variable's docker run args
  local missing=$1
  shift 2
  if docker run --rm "${CLOUD_BASE_ENV[@]}" "$@" "$API_IMAGE" >/tmp/api-upload-settings.log 2>&1; then
    fail "api started without ${missing}"
  fi
  grep '"startup.refused"' /tmp/api-upload-settings.log | grep -q "$missing" \
    || fail "no startup.refused line naming ${missing}"
  grep -q "$LEAK" /tmp/api-upload-settings.log && fail "secret in the refusal output (${missing})"
  return 0
}
expect_upload_refusal EXTRACTION_DAILY_LIMIT_PER_ORG -- \
  -e SUPABASE_PUBLISHABLE_KEY=sb_publishable_smoke-placeholder
expect_upload_refusal SUPABASE_PUBLISHABLE_KEY -- -e EXTRACTION_DAILY_LIMIT_PER_ORG=200

echo "--- api: serves /health on \$PORT, hides docs, logs no secrets or query strings"
docker run -d --name po-smoke-api -p 18080:9123 -e PORT=9123 "${CLOUD_ENV[@]}" "$API_IMAGE" >/dev/null
wait_http http://127.0.0.1:18080/health
test "$(curl -s http://127.0.0.1:18080/health)" = '{"status":"ok"}' || fail "/health body"
curl -s -D - -o /dev/null http://127.0.0.1:18080/health | grep -qi '^server:' && fail "server header"
for path in /docs /openapi.json /redoc; do
  test "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:18080$path")" = 404 \
    || fail "$path must be 404 outside local"
done
curl -s -o /dev/null "http://127.0.0.1:18080/me?token_hash=SECRET-QUERY"
# Wait for the last request's log line (the log driver can lag), then check for leaks.
wait_log po-smoke-api '"path": "/me"' || fail "no request log"
docker logs po-smoke-api 2>&1 | grep -E "$LEAK|SECRET-QUERY" && fail "secret in api logs"

echo "--- worker: starts with extraction off (the default), stops cleanly on SIGTERM"
docker run -d --name po-smoke-worker "${CLOUD_ENV[@]}" "$API_IMAGE" python -m app.worker >/dev/null
# Stop only once it runs (signal handlers installed), and give the log driver a moment
# to flush after the stop: a fixed sleep + one read was flaky (0.5c `qa`).
# EXTRACTION_ENABLED is unset, so the kill switch holds (M1 PR 12): `worker.disabled`, no
# DB connection (the smoke has no database), never the queue loop.
wait_log po-smoke-worker '"worker.disabled"' || fail "no worker.disabled"
docker stop -t 10 po-smoke-worker >/dev/null
test "$(docker inspect -f '{{.State.ExitCode}}' po-smoke-worker)" = 0 || fail "worker exit code"
wait_log po-smoke-worker '"worker.stopped"' || fail "no worker.stopped"
docker logs po-smoke-worker 2>&1 | grep -q "$LEAK" && fail "secret in worker logs"
docker logs po-smoke-worker 2>&1 | grep -q '"worker.started"' && fail "queue loop ran with extraction off"
# Started like Railway starts it (exec form, no shell): PID 1, and the exec check passes
# (ADR 0012, plan D6; PO_DEPLOYED=1 comes from the image).
docker logs po-smoke-worker 2>&1 | grep '"worker.process"' | grep -q '"pid": 1[,}]' \
  || fail "worker.process must show the worker as PID 1"
docker logs po-smoke-worker 2>&1 | grep -q '"worker.not_exec"' && fail "worker refused its exec start"

echo "--- worker: refuses to run under a shell parent (exit 3, worker.not_exec)"
# `; exit $?` keeps sh as the parent (a lone command would be exec'ed by dash).
set +e
docker run --rm "${CLOUD_ENV[@]}" --entrypoint sh "$API_IMAGE" -c 'python -m app.worker; exit $?' \
  >/tmp/worker-shell.log 2>&1
code=$?
set -e
test "$code" = 3 || fail "worker under a shell exited $code, expected 3"
grep -q '"worker.not_exec"' /tmp/worker-shell.log || fail "no worker.not_exec"
grep -qE '"worker\.(started|disabled)"' /tmp/worker-shell.log && fail "worker started under a shell"
grep -q "$LEAK" /tmp/worker-shell.log && fail "secret in worker logs (shell parent)"

# P4 (ADR 0013, plan D5): with APP_ENV=prod, an admin Supabase key in the environment stops
# both processes before Settings load. The log names the variable, never the value.
ADMIN_DUMMY=sb_secret_SMOKE-DUMMY-must-not-leak
PROD_ENV=(
  -e APP_ENV=prod
  -e "DATABASE_URL=postgresql://u:${LEAK}@db.invalid:5432/postgres?sslmode=require"
  -e "DATABASE_CA_CERT=${CA_PEM}"
  -e SUPABASE_URL=https://example.supabase.co
  -e WEB_ORIGIN=https://web.example.com
  -e "SUPABASE_SECRET_KEY=${ADMIN_DUMMY}"
)
expect_refused_start() { # name log expected_exit_code("" = any non-zero) -- docker run args...
  local name=$1 log=$2 expected=$3
  shift 4
  set +e
  docker run --rm "$@" >"$log" 2>&1
  local code=$?
  set -e
  test "$code" != 0 || fail "$name started with APP_ENV=prod and SUPABASE_SECRET_KEY"
  test -z "$expected" || test "$code" = "$expected" || fail "$name exited $code, expected $expected"
  grep '"startup.refused"' "$log" | grep -q 'SUPABASE_SECRET_KEY' \
    || fail "$name: no startup.refused line naming SUPABASE_SECRET_KEY"
  grep -qE "$ADMIN_DUMMY|$LEAK" "$log" && fail "$name: a secret value is in the output"
  return 0
}

echo "--- worker: APP_ENV=prod refuses SUPABASE_SECRET_KEY (exit 2), names only"
# Exec form, as on Railway (no shell parent): the refusal, not the exec check, stops it.
expect_refused_start worker /tmp/worker-p4.log 2 -- "${PROD_ENV[@]}" "$API_IMAGE" python -m app.worker
grep -qE '"worker\.(started|disabled)"' /tmp/worker-p4.log && fail "worker started despite the refusal"

echo "--- api: APP_ENV=prod refuses SUPABASE_SECRET_KEY, names only"
expect_refused_start api /tmp/api-p4.log "" -- "${PROD_ENV[@]}" "$API_IMAGE"

# M1 PR 15 (`sec` L-1): the scripted fake LLM ships in the image (app/llm/scripted.py), so
# the image itself must refuse it: APP_ENV=dev, and APP_ENV=local in the deployed image
# (PO_DEPLOYED=1). A worker on the fake would turn real POs into made-up data.
echo "--- worker: LLM_PROVIDER=fake with LLM_FAKE_SCRIPT is refused in the image"
for fake_env in dev local; do
  set +e
  docker run --rm "${CLOUD_BASE_ENV[@]}" -e "APP_ENV=${fake_env}" -e EXTRACTION_ENABLED=true \
    -e LLM_PROVIDER=fake -e LLM_FAKE_SCRIPT=/tmp/fake-llm.json \
    "$API_IMAGE" python -m app.worker >/tmp/worker-fake.log 2>&1
  code=$?
  set -e
  test "$code" != 0 || fail "worker started on the fake LLM (APP_ENV=${fake_env})"
  grep -qE '"worker\.(started|disabled)"' /tmp/worker-fake.log \
    && fail "worker ran on the fake LLM (APP_ENV=${fake_env})"
  grep -q "$LEAK" /tmp/worker-fake.log && fail "secret in worker logs (fake LLM refusal)"
done

echo "::group::build web"
docker build -t "$WEB_IMAGE" \
  --build-arg NEXT_PUBLIC_API_URL=https://api.example.test \
  --build-arg NEXT_PUBLIC_SUPABASE_URL=https://ref.supabase.co \
  --build-arg NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY=sb_publishable_placeholder \
  apps/web
echo "::endgroup::"

# Builds that must be refused by the Dockerfile's guard. The expected text only exists
# in the guard's real output ("build refused: NAME ..."), never in the echoed RUN line.
expect_refused_build() { # api_url supabase_url key expected_name
  if docker build --progress=plain -t po-agent-web:refused \
    --build-arg "NEXT_PUBLIC_API_URL=$1" \
    --build-arg "NEXT_PUBLIC_SUPABASE_URL=$2" \
    --build-arg "NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY=$3" \
    apps/web >/tmp/web-refused.log 2>&1; then
    fail "web built with API_URL='$1' SUPABASE_URL='$2' KEY='$3'"
  fi
  grep -q "build refused: $4 " /tmp/web-refused.log || fail "web build failed for another reason ($4)"
}

echo "--- web image: a secret key as the publishable key fails the build"
expect_refused_build https://api.example.test https://ref.supabase.co sb_secret_not-a-real-key \
  NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY

echo "--- web image: a missing or unresolved URL fails the build"
for bad in "" "https://" 'https://${{api.RAILWAY_PUBLIC_DOMAIN}}' "http://api.example.test"; do
  expect_refused_build "$bad" https://ref.supabase.co sb_publishable_placeholder NEXT_PUBLIC_API_URL
done
expect_refused_build https://api.example.test "" sb_publishable_placeholder NEXT_PUBLIC_SUPABASE_URL

echo "--- web image: contents"
docker run --rm --entrypoint sh "$WEB_IMAGE" -c '
  test "$(id -u)" != 0 || { echo "runs as root"; exit 1; }
  test -f /app/server.js || { echo "no standalone server"; exit 1; }
  ! test -w /app/server.js || { echo "runtime user can rewrite server.js"; exit 1; }
  test -w /app/.next/cache || { echo ".next/cache must be writable"; exit 1; }
  # The build args must really be inlined: NEXT_PUBLIC_* are fixed at build time. Today
  # both are used by server code only (no browser Supabase client yet, ADR 0007).
  grep -rqF "https://api.example.test" /app/.next/server || { echo "API URL not in the build"; exit 1; }
  grep -rqF "https://ref.supabase.co" /app/.next/server || { echo "Supabase URL not in the build"; exit 1; }
  if find /app -path /app/node_modules -prune -o \( -name ".env*" -o -name "*.test.*" -o -name e2e \) -print | grep -q .; then
    echo "unexpected files"; exit 1
  fi
' || fail "web image contents"

echo "--- web: serves /healthz on \$PORT, redirects /app without a session"
docker run -d --name po-smoke-web -p 18081:4567 -e PORT=4567 "$WEB_IMAGE" >/dev/null
wait_http http://127.0.0.1:18081/healthz
test "$(curl -s http://127.0.0.1:18081/healthz)" = '{"status":"ok"}' || fail "/healthz body"
# Checked on a page: route handlers like /healthz never send X-Powered-By.
curl -s -D - -o /dev/null http://127.0.0.1:18081/login | grep -qi '^x-powered-by:' && fail "x-powered-by"
test "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18081/app)" = 307 || fail "/app redirect"

echo "OK: images build and start as expected"
