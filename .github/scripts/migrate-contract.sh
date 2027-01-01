#!/usr/bin/env bash
# Contract test for .github/scripts/supabase-migrate.sh (CI `db` job, last step; M2 PR 1).
# Runs migrate's exact commands against the local stack, in a throwaway copy of supabase/,
# and checks what the hosted runs and our rollback rely on:
#   1. plan / apply / history / advisors work with the pinned CLI (flags, JSON shapes);
#   2. a migration file is applied in one transaction: a file that fails halfway leaves
#      none of its changes and no history row (CLI 3.8.0 migration-apply.ts batches a file's
#      statements with one Sync; tests/test_migrations_transactional.py refuses the
#      statements that would break that);
#   3. with a CA file the script demands TLS verify-full: no plaintext fallback;
#   4. the password in the URL never appears in the output, on success or on failure
#      (wrong password, refused port, bad URL, a failing migration), in any encoding.
#   5. the CLI's non-local path (the db container's bridge address, not loopback): an apply
#      without --yes is refused with nothing changed, and a failing file still leaves
#      nothing behind. 127.0.0.1 counts as local in the CLI (no consent, no role step-down),
#      so steps 1-4 alone would not show that. TLS to a real hosted pooler is still only
#      checked by the owner's dry run and 0-pending apply on dev.
# Changes the local postgres password: run it only as the job's last step.
# Usage: .github/scripts/migrate-contract.sh   (stack running)
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
command -v psql > /dev/null || { echo "FAIL: psql is not installed" >&2; exit 1; }
here="$(cd "$(dirname "$0")" && pwd)"
migrate="$here/supabase-migrate.sh"
hex() { openssl rand -hex 16; }
core1="$(hex)"; core2="$(hex)"; core3="$(hex)"
pw="mc$core1"
# Reserved URL characters; percent-encoded in the URL (sec L3).
pw_rich="R@:/%#&?$core2"
pw_rich_url="R%40%3A%2F%25%23%26%3F$core2"
wrong="mw$core3"
# Masked in the job log; the leak check below searches the raw output for the hex cores,
# which catches every encoding of the three passwords.
if [ -n "${GITHUB_ACTIONS:-}" ]; then
  # The runner decodes %25 in a mask value, so the URL form is registered with % as %25.
  for m in "$pw" "$pw_rich" "${pw_rich_url//%/%25}" "$wrong" "$core1" "$core2" "$core3"; do
    echo "::add-mask::$m"
  done
fi
url="postgresql://postgres:$pw@127.0.0.1:54322/postgres"
rich_url="postgresql://postgres:$pw_rich_url@127.0.0.1:54322/postgres"

work="$(mktemp -d)"
log="$work/all-output.log"
: > "$log"
export MIGRATE_WORKDIR="$work/project" MIGRATE_OUT="$work" MIGRATE_LOCAL_PLAINTEXT=1
mkdir -p "$MIGRATE_WORKDIR"
git ls-files -z supabase | while IFS= read -r -d '' f; do
  mkdir -p "$MIGRATE_WORKDIR/$(dirname "$f")"; cp "$f" "$MIGRATE_WORKDIR/$f"
done
# Same storage-api pin as the running stack (the CLI reads it when it loads the project).
mkdir -p "$MIGRATE_WORKDIR/supabase/.temp"
if [ -f supabase/.temp/storage-version ]; then
  cp supabase/.temp/storage-version "$MIGRATE_WORKDIR/supabase/.temp/"
fi

fail() { echo "FAIL: $*" >&2; exit 1; }
sql() { psql "$admin_url" -v ON_ERROR_STOP=1 -tAc "$1"; }
# Since supabase/postgres 17.12 (CLI 3.8.0) `postgres` is not a superuser and can't change
# its own password ("Only superusers can alter privileged roles"); supabase_admin can, over
# the container's local socket (pg_hba: trust for supabase_admin). Only the password
# changes use it: every migrate command and check runs as `postgres`, as on a hosted project.
db_container="$(docker ps --filter 'name=^supabase_db_' --format '{{.Names}}')"
[ "$(printf '%s\n' "$db_container" | grep -c .)" = 1 ] || fail "expected exactly one db container"
# The statement goes in on stdin, so the password changes put no password in any process's
# arguments. A failed statement is logged by the server (container stdout): never collect
# the db container's logs from this job.
set_postgres_password() {
  case "$1" in *"'"* | *\\*) fail "password must not contain quotes or backslashes" ;; esac
  printf "alter role postgres with password '%s';\n" "$1" \
    | docker exec -i "$db_container" psql -U supabase_admin -d postgres -v ON_ERROR_STOP=1 -q -f -
}
# run <expect: ok|fail> <label> <command...>: output (and any JSON result) goes to the log.
run() {
  local expect="$1" label="$2" rc=0; shift 2
  echo "::group::$label"
  rm -f "$work"/*.json
  "$@" > "$work/step.log" 2>&1 || rc=$?
  cat "$work/step.log"
  cat "$work/step.log" >> "$log"
  for j in "$work"/*.json; do [ -f "$j" ] && cat "$j" >> "$log"; done
  echo "::endgroup::"
  if [ "$expect" = ok ] && [ "$rc" -ne 0 ]; then fail "$label: exit $rc"; fi
  if [ "$expect" = fail ] && [ "$rc" -eq 0 ]; then fail "$label: expected a failure"; fi
  return 0
}
pending() { jq -r '.migrations | join(",")' "$work/plan.json"; }

set_postgres_password "$pw"
admin_url="$url"

# 1. The stack already has every migration: nothing pending, histories match.
MIGRATE_DB_URL="$url" run ok "plan (up to date)" "$migrate" plan
[ "$(pending)" = "" ] || fail "fresh stack should have no pending migration"
MIGRATE_DB_URL="$url" run ok "history (up to date)" "$migrate" history

# 2. One new migration: planned, applied, recorded; advisors pass.
ok_file="29991231000000_migrate_contract_ok.sql"
printf 'create schema migrate_contract;\ncreate table migrate_contract.ok (id int);\n' \
  > "$MIGRATE_WORKDIR/supabase/migrations/$ok_file"
MIGRATE_DB_URL="$url" run ok "plan (one pending)" "$migrate" plan
[ "$(pending)" = "$ok_file" ] || fail "plan should list exactly $ok_file"
MIGRATE_DB_URL="$url" run ok "apply" "$migrate" apply
[ "$(sql "select to_regclass('migrate_contract.ok') is not null")" = t ] || fail "ok table missing"
MIGRATE_DB_URL="$url" run ok "history (after apply)" "$migrate" history
MIGRATE_DB_URL="$url" run ok "advisors" "$migrate" advisors

# 3. A migration that fails halfway: nothing of it stays, no history row.
bad_file="29991231000001_migrate_contract_fail.sql"
printf 'create table migrate_contract.partial (id int);\ninsert into migrate_contract.ok values (1);\nselect 1/0;\n' \
  > "$MIGRATE_WORKDIR/supabase/migrations/$bad_file"
MIGRATE_DB_URL="$url" run fail "apply (failing migration)" "$migrate" apply
# It must have failed in the SQL (division by zero), not before any SQL ran.
grep -q 'division by zero' "$work/step.log" || fail "the failing migration did not reach its SQL"
[ "$(sql "select to_regclass('migrate_contract.partial') is null")" = t ] \
  || fail "a failed migration left its table: the file was not one transaction"
[ "$(sql "select count(*) from migrate_contract.ok")" = 0 ] \
  || fail "a failed migration left its row: the file was not one transaction"
[ "$(sql "select count(*) from supabase_migrations.schema_migrations where version = '29991231000001'")" = 0 ] \
  || fail "a failed migration was recorded in the history"
MIGRATE_DB_URL="$url" run fail "history (local ahead)" "$migrate" history
rm "$MIGRATE_WORKDIR/supabase/migrations/$bad_file"

# 4. A password with reserved URL characters works, percent-encoded.
set_postgres_password "$pw_rich"
admin_url="$rich_url"
MIGRATE_DB_URL="$rich_url" run ok "plan (reserved characters in the password)" "$migrate" plan
MIGRATE_DB_URL="$rich_url" run ok "history (reserved characters in the password)" "$migrate" history

# 4b. The CLI's non-local path, through the db container's bridge address (not loopback).
#     The CLI is called directly: the script only accepts a local target without a CA.
# First address only: with several networks the template would join them.
db_ip="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' \
  "$db_container" | awk '{print $1}')"
[[ "$db_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "no bridge address for the db container"
remote_url="postgresql://postgres:$pw_rich_url@$db_ip:5432/postgres"
push_remote() {
  supabase db push --workdir "$MIGRATE_WORKDIR" --remote="$remote_url" --output-format json "$@"
}
ok2_file="29991231000002_migrate_contract_ok2.sql"
printf 'create table migrate_contract.ok2 (id int);\n' \
  > "$MIGRATE_WORKDIR/supabase/migrations/$ok2_file"
run fail "apply without --yes (non-local)" push_remote
grep -q 'Confirmation required' "$work/step.log" || fail "non-local apply failed, but not on consent"
[ "$(sql "select to_regclass('migrate_contract.ok2') is null")" = t ] \
  || fail "an apply without --yes changed the database"
run ok "apply with --yes (non-local)" push_remote --yes
[ "$(sql "select to_regclass('migrate_contract.ok2') is not null")" = t ] || fail "ok2 table missing"
bad2_file="29991231000003_migrate_contract_fail2.sql"
printf 'create table migrate_contract.partial2 (id int);\ninsert into migrate_contract.ok2 values (1);\nselect 1/0;\n' \
  > "$MIGRATE_WORKDIR/supabase/migrations/$bad2_file"
run fail "apply (failing migration, non-local)" push_remote --yes
grep -q 'division by zero' "$work/step.log" || fail "the non-local failing migration did not reach its SQL"
[ "$(sql "select to_regclass('migrate_contract.partial2') is null")" = t ] \
  || fail "non-local: a failed migration left its table"
[ "$(sql "select count(*) from migrate_contract.ok2")" = 0 ] \
  || fail "non-local: a failed migration left its row"
[ "$(sql "select count(*) from supabase_migrations.schema_migrations where version = '29991231000003'")" = 0 ] \
  || fail "non-local: a failed migration was recorded in the history"
rm "$MIGRATE_WORKDIR/supabase/migrations/$bad2_file"

# 5. Failures before any SQL: wrong password (every command), refused port, unparsable URL.
for cmd in plan apply history advisors; do
  MIGRATE_DB_URL="postgresql://postgres:$wrong@127.0.0.1:54322/postgres" \
    run fail "$cmd (wrong password)" "$migrate" "$cmd"
  # SCRAM must be what refused it (not a trust rule or an unrelated error).
  grep -q "password authentication failed" "$work/step.log" \
    || fail "$cmd (wrong password) failed, but not on the password"
done
MIGRATE_DB_URL="postgresql://postgres:$pw_rich_url@127.0.0.1:1/postgres" \
  run fail "plan (refused port)" "$migrate" plan
MIGRATE_DB_URL="postgresql://postgres:$pw_rich_url@127.0.0.1:notaport/postgres" \
  run fail "apply (bad URL)" "$migrate" apply

# 6. With a CA file, TLS verify-full is demanded: the local stack (plaintext, or TLS with a
#    certificate this CA didn't sign) must be refused, not reached in plaintext.
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=migrate-contract" \
  -keyout "$work/ca.key" -out "$work/ca.crt" 2> /dev/null
MIGRATE_CA_FILE="$work/ca.crt" MIGRATE_DB_URL="$rich_url" \
  run fail "plan (verify-full, untrusted server)" env -u MIGRATE_LOCAL_PLAINTEXT "$migrate" plan
# It must fail on TLS, not for some unrelated reason that would hide a plaintext fallback.
if grep -q -i 'parse connection string' "$work/step.log" \
  || ! grep -q -i -E 'does not support SSL|self[- ]signed|unable to verify|certificate' "$work/step.log"; then
  fail "verify-full failed, but not on TLS"
fi
# And without a CA the script refuses a non-local target before calling the CLI.
MIGRATE_DB_URL="postgresql://postgres:$pw_rich_url@db.example.com:5432/postgres" \
  run fail "plan (no CA, not local)" env -u MIGRATE_LOCAL_PLAINTEXT "$migrate" plan

# 7. No password in any output: the hex cores catch raw, encoded and decoded forms.
for core in "$core1" "$core2" "$core3"; do
  rc=0; grep -q -F "$core" "$log" || rc=$?
  case "$rc" in
    0) fail "a password appeared in the CLI output" ;;
    1) ;;
    *) fail "leak check could not read the log (grep exit $rc)" ;;
  esac
done

set_postgres_password postgres
echo "migrate contract: OK"
