#!/usr/bin/env bash
# The hosted-migration commands of .github/workflows/migrate.yml, in one place, so the CI
# `db` job's contract test (.github/scripts/migrate-contract.sh) runs exactly what migrate
# runs, against the local stack. A CLI upgrade that renames a flag, adds a prompt or
# changes a JSON shape then fails in CI before it reaches a hosted project (D1, M2 PR 1).
#
# Usage: supabase-migrate.sh plan|apply|history|advisors
#   MIGRATE_DB_URL   postgres URL of the target (required; never printed by this script)
#   MIGRATE_WORKDIR  project folder holding supabase/ (default: the current directory)
#   MIGRATE_OUT      folder for the JSON results (default: $RUNNER_TEMP, else /tmp)
#   MIGRATE_CA_FILE  Supabase CA certificate: the target is reached with TLS verify-full
#                    (chain + hostname), whatever sslmode the URL carries (sec M1)
#   MIGRATE_LOCAL_PLAINTEXT=1  only for the contract test: no CA, and only a 127.0.0.1 /
#                    localhost target is accepted
#
# Never pushes roles (the local po_api password, A2) or seeds: no --include-roles,
# --include-seed or --include-all, and every plan/apply result is checked for them.
# --yes (CLI v3 consent for a hosted change) is passed by `apply` only.
# The JSON checks fail closed: a missing or renamed field is an error, not "0 pending".
set -euo pipefail

: "${MIGRATE_DB_URL:?MIGRATE_DB_URL is not set}"
workdir="${MIGRATE_WORKDIR:-.}"
out="${MIGRATE_OUT:-${RUNNER_TEMP:-/tmp}}"
export SUPABASE_TELEMETRY_DISABLED=1
# v3 reads supabase/.env.<SUPABASE_ENV> files and SUPABASE_* variables over config.toml;
# a fixed name keeps a stray .env.development out of the run.
export SUPABASE_ENV=ci

fail() { echo "::error::$*" >&2; exit 1; }

# CLI v3 falls back from every global flag to a SUPABASE_<FLAG> variable (SUPABASE_YES would
# pre-approve hosted changes, SUPABASE_DEBUG, SUPABASE_WORKDIR, ...): only these may be set
# (sec L4).
for name in $(compgen -e); do
  case "$name" in
    SUPABASE_TELEMETRY_DISABLED|SUPABASE_ENV|SUPABASE_INTERNAL_IMAGE_REGISTRY) ;;
    SUPABASE_*) fail "unexpected environment variable $name (see supabase-migrate.sh)" ;;
  esac
done

# The URL the CLI gets. Hosted: sslmode / sslrootcert / client-cert parameters of the secret
# are dropped and replaced by verify-full against the CA file, so a missing or weak sslmode
# can't fall back to plaintext or an unverified certificate (CLI 3.8.0: unset / prefer try TLS
# then plaintext, require doesn't verify). Never printed.
if [ -n "${MIGRATE_CA_FILE:-}" ]; then
  grep -q -- '-----BEGIN CERTIFICATE-----' "$MIGRATE_CA_FILE" 2>/dev/null \
    || fail "MIGRATE_CA_FILE is not a certificate file"
  base="${MIGRATE_DB_URL%%\?*}"
  query=""
  if [[ "$MIGRATE_DB_URL" == *\?* ]]; then query="${MIGRATE_DB_URL#*\?}"; fi
  kept=()
  IFS="&" read -r -a params <<< "$query"
  for p in "${params[@]+"${params[@]}"}"; do
    case "${p%%=*}" in
      ""|sslmode|sslrootcert|sslcert|sslkey|sslpassword|sslnegotiation) ;;
      *) kept+=("$p") ;;
    esac
  done
  kept+=("sslmode=verify-full" "sslrootcert=$MIGRATE_CA_FILE")
  target_url="$base?$(IFS='&'; printf '%s' "${kept[*]}")"
elif [ "${MIGRATE_LOCAL_PLAINTEXT:-}" = 1 ]; then
  case "$MIGRATE_DB_URL" in
    postgresql://*@127.0.0.1:*|postgresql://*@localhost:*) target_url="$MIGRATE_DB_URL" ;;
    *) fail "MIGRATE_LOCAL_PLAINTEXT is for a local target only" ;;
  esac
else
  fail "MIGRATE_CA_FILE is required (TLS verify-full to the hosted database)"
fi

# json <file> <command...>: runs the CLI with its JSON result in <file>, always prints the
# result (also the error envelope when the CLI fails), then returns the CLI's exit code.
json() {
  local file="$1" rc=0; shift
  "$@" > "$file" || rc=$?
  cat "$file"; echo
  return "$rc"
}

# Shape of `db push --output-format json` (CLI 3.8.0 db-push-core.ts): a flat object with
# array fields migrations / seeds / roles (also when up to date).
push_shape='(.migrations | type) == "array" and (.seeds | type) == "array" and (.roles | type) == "array"'
no_roles_or_seeds='(.roles | length) == 0 and (.seeds | length) == 0'

case "${1:-}" in
  plan)
    json "$out/plan.json" supabase db push --workdir "$workdir" --remote="$target_url" \
      --dry-run --output-format json
    jq -e "$push_shape" "$out/plan.json" > /dev/null || fail "Unexpected db push plan JSON"
    jq -r '"Pending migrations: " + (.migrations | length | tostring)' "$out/plan.json"
    jq -r '.migrations[]' "$out/plan.json"
    jq -e "$no_roles_or_seeds" "$out/plan.json" > /dev/null \
      || fail "The plan includes roles or seeds; they must never be pushed"
    ;;
  apply)
    json "$out/apply.json" supabase db push --workdir "$workdir" --remote="$target_url" \
      --yes --output-format json
    jq -e "$push_shape" "$out/apply.json" > /dev/null || fail "Unexpected db push JSON"
    jq -e "$no_roles_or_seeds" "$out/apply.json" > /dev/null \
      || fail "The push included roles or seeds"
    ;;
  history)
    json "$out/list.json" supabase migration list --workdir "$workdir" \
      --remote="$target_url" --output-format json
    # Rows are {local, remote, time}; a side that lacks a version is "" (list.format.ts).
    jq -e '(.migrations | type) == "array" and (.migrations | length) > 0
           and all(.migrations[]; (.local | type) == "string" and .local != "" and .local == .remote)' \
      "$out/list.json" > /dev/null || fail "Local and remote migration histories differ"
    ;;
  advisors)
    # Errors fail the run; warnings are listed (some are deliberate, e.g. A21).
    supabase db advisors --workdir "$workdir" --remote="$target_url" --type all --fail-on error
    ;;
  *)
    fail "usage: supabase-migrate.sh plan|apply|history|advisors"
    ;;
esac
