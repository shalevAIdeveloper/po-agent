"""Guards .github/workflows/migrate.yml and .github/scripts/supabase-migrate.sh (M2 PR 1).

migrate.yml applies migrations to hosted projects with the `postgres` session-pooler URL.
These tests pin what keeps that safe across CLI upgrades: one CLI version everywhere, the
secret only where it is needed and never under a SUPABASE_* name, no roles or seeds, the
v3 consent flag on the apply only, TLS verify-full to the hosted database, a CLI binary
checked by sha256, and JSON checks that fail closed.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPTS = ROOT / ".github" / "scripts"
MIGRATE = (WORKFLOWS / "migrate.yml").read_text(encoding="utf-8")
CI = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
SCRIPT = (SCRIPTS / "supabase-migrate.sh").read_text(encoding="utf-8")
CONTRACT = (SCRIPTS / "migrate-contract.sh").read_text(encoding="utf-8")
_PINNED = re.compile(r"^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}$")

CLI_VERSION = "3.8.0"
INSTALLER = (SCRIPTS / "install-supabase-cli.sh").read_text(encoding="utf-8")
INSTALL_STEP = "run: .github/scripts/install-supabase-cli.sh\n"
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"


def _steps(workflow: str) -> list[str]:
    body = workflow.split("\n    steps:\n", 1)[1]
    return ["      - " + s for s in re.split(r"\n      - ", "\n" + body)[1:]]


def test_actions_are_pinned_to_commit_shas() -> None:
    refs = re.findall(r"uses:\s*(\S+)", MIGRATE)
    assert refs
    assert [ref for ref in refs if not _PINNED.match(ref)] == []


def test_one_pinned_cli_binary_everywhere() -> None:
    # migrate, db and e2e-auth run the binary the contract test ran; no npm/bun install
    # (sec M2: setup-cli v3 resolves the npm package's dependencies at install time).
    assert (MIGRATE + CI).count(INSTALL_STEP) == 3
    assert MIGRATE.count(INSTALL_STEP) == 1
    for path in WORKFLOWS.glob("*.yml"):
        assert "supabase/setup-cli" not in path.read_text(encoding="utf-8"), path.name
    assert f'VERSION="{CLI_VERSION}"\n' in INSTALLER
    assert re.search(r'^SHA256="[0-9a-f]{64}"$', INSTALLER, re.MULTILINE)
    assert "sha256sum --check --strict" in INSTALLER
    assert "--proto '=https'" in INSTALLER
    assert "https://github.com/supabase/cli/releases/download/v${VERSION}/" in INSTALLER
    assert "npm" not in INSTALLER.split("set -euo pipefail", 1)[1]
    # The check runs before the binary is unpacked or run.
    body = INSTALLER.split("set -euo pipefail", 1)[1]
    assert body.index("sha256sum") < body.index("tar -xzf") < body.index('"$dir/supabase"')


def test_ci_keeps_the_image_registry_setup_cli_used_to_export() -> None:
    for job, next_job in (("e2e-auth", "db"), ("db", "images")):
        body = CI.split(f"\n  {job}:\n", 1)[1].split(f"\n  {next_job}:\n", 1)[0]
        env = body.split("\n    env:\n", 1)[1].split("\n    steps:\n", 1)[0]
        assert "SUPABASE_INTERNAL_IMAGE_REGISTRY: ghcr.io" in env, job


def test_hosted_target_is_always_tls_verify_full() -> None:
    # sec M1: the CLI falls back to plaintext for an unset/prefer sslmode and doesn't verify
    # for require, so the script replaces any TLS parameter with verify-full + the CA.
    tls = SCRIPT.split('if [ -n "${MIGRATE_CA_FILE:-}" ]; then', 1)[1].split("\nfi\n", 1)[0]
    assert "sslmode|sslrootcert|sslcert|sslkey|sslpassword|sslnegotiation" in tls
    assert 'kept+=("sslmode=verify-full" "sslrootcert=$MIGRATE_CA_FILE")' in tls
    assert 'fail "MIGRATE_CA_FILE is required' in tls
    plaintext = tls.split('elif [ "${MIGRATE_LOCAL_PLAINTEXT:-}" = 1 ]; then', 1)[1]
    assert "postgresql://*@127.0.0.1:*|postgresql://*@localhost:*)" in plaintext
    assert "MIGRATE_LOCAL_PLAINTEXT" not in MIGRATE
    check = next(s for s in _steps(MIGRATE) if "name: Environment is configured" in s)
    assert "MIGRATE_CA_CERT: ${{ vars.SUPABASE_DB_CA_CERT }}" in check
    assert 'echo "MIGRATE_CA_FILE=$RUNNER_TEMP/supabase-ca.crt" >> "$GITHUB_ENV"' in check
    assert '-z "$MIGRATE_CA_CERT"' in check


def test_only_known_supabase_variables_reach_the_cli() -> None:
    # sec L4: every global flag falls back to SUPABASE_<FLAG> (SUPABASE_YES, ...).
    allow = SCRIPT.split("compgen -e", 1)[1].split("done", 1)[0]
    assert "SUPABASE_TELEMETRY_DISABLED|SUPABASE_ENV|SUPABASE_INTERNAL_IMAGE_REGISTRY) ;;" in allow
    assert 'fail "unexpected environment variable' in allow
    assert SCRIPT.index("compgen -e") < SCRIPT.index("supabase db push")


def test_password_is_masked_on_its_own() -> None:
    check = next(s for s in _steps(MIGRATE) if "name: Environment is configured" in s)
    assert 'echo "::add-mask::$pw"' in check
    assert "printf '%b'" in check
    assert check.index("::add-mask::") < check.index("::error::")


def test_one_checkout_pin_in_every_workflow() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        uses = re.findall(r"uses: (actions/checkout@.*)", path.read_text(encoding="utf-8"))
        assert set(uses) <= {CHECKOUT}, path.name


def test_permissions_are_contents_read_only() -> None:
    assert re.search(r"^permissions:\n  contents: read\n", MIGRATE, re.MULTILINE)
    assert "write" not in MIGRATE


def test_runs_are_serial_and_never_cancelled() -> None:
    assert "cancel-in-progress: false" in MIGRATE


def test_triggers_are_dev_pushes_and_dispatch_only() -> None:
    on = MIGRATE.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.search(r"^  push:\n    branches: \[dev\]\n", on, re.MULTILINE)
    assert "pull_request" not in on
    assert "workflow_dispatch:" in on


def test_secret_reaches_only_the_steps_that_use_it_and_never_as_supabase_var() -> None:
    steps = _steps(MIGRATE)
    with_secret = [s for s in steps if "secrets.SUPABASE_DB_URL" in s]
    assert len(with_secret) == 5
    for step in with_secret:
        assert "MIGRATE_DB_URL: ${{ secrets.SUPABASE_DB_URL }}" in step
        assert step.count("secrets.") == 1
    for step in steps:
        if "uses:" in step:
            assert "secrets." not in step
    # CLI v3 reads SUPABASE_* variables as settings; the URL must not be one of them.
    assert not re.search(r"SUPABASE_(DB_URL|PROJECT_REF)\s*:", MIGRATE)
    job_env = MIGRATE.split("\n    env:\n", 1)[1].split("\n    steps:\n", 1)[0]
    assert "secrets." not in job_env


def test_each_step_runs_the_shared_script() -> None:
    for sub in ("plan", "apply", "history", "advisors"):
        assert f"run: .github/scripts/supabase-migrate.sh {sub}\n" in MIGRATE
    assert "supabase db push" not in MIGRATE
    apply = next(s for s in _steps(MIGRATE) if "supabase-migrate.sh apply" in s)
    history = next(s for s in _steps(MIGRATE) if "supabase-migrate.sh history" in s)
    assert "if: env.APPLY == 'true'" in apply
    assert "if: env.APPLY == 'true'" in history


def test_telemetry_off_and_fixed_supabase_env() -> None:
    assert 'SUPABASE_TELEMETRY_DISABLED: "1"' in MIGRATE
    assert "SUPABASE_ENV: ci" in MIGRATE
    assert "export SUPABASE_TELEMETRY_DISABLED=1" in SCRIPT
    assert "export SUPABASE_ENV=ci" in SCRIPT
    for job, next_job in (("e2e-auth", "db"), ("db", "images")):
        body = CI.split(f"\n  {job}:\n", 1)[1].split(f"\n  {next_job}:\n", 1)[0]
        env = body.split("\n    env:\n", 1)[1].split("\n    steps:\n", 1)[0]
        assert 'SUPABASE_TELEMETRY_DISABLED: "1"' in env, job


def test_script_never_pushes_roles_or_seeds() -> None:
    for flag in ("--include-roles", "--include-seed", "--include-all", "--password"):
        assert flag not in SCRIPT.split("set -euo pipefail", 1)[1], flag
    assert "$no_roles_or_seeds" in SCRIPT.split("\n  plan)\n", 1)[1].split(";;", 1)[0]
    assert "$no_roles_or_seeds" in SCRIPT.split("\n  apply)\n", 1)[1].split(";;", 1)[0]


def test_yes_only_on_apply() -> None:
    cases = {
        name: SCRIPT.split(f"\n  {name})\n", 1)[1].split(";;", 1)[0]
        for name in ("plan", "apply", "history", "advisors")
    }
    assert "--yes" in cases["apply"]
    assert "--dry-run" in cases["plan"]
    for name in ("plan", "history", "advisors"):
        assert "--yes" not in cases[name], name
    assert SCRIPT.count("--yes") == 2  # the apply call and the header comment


def test_script_uses_remote_flag_and_never_prints_the_url() -> None:
    assert "--db-url" not in SCRIPT
    assert SCRIPT.count('--remote="$target_url"') == 4
    assert '--remote="$MIGRATE_DB_URL"' not in SCRIPT
    body = SCRIPT.split("set -euo pipefail", 1)[1]
    for line in body.splitlines():
        if re.search(r"\b(echo|printf|cat)\b", line) and not line.strip().startswith("target_url="):
            assert "MIGRATE_DB_URL" not in line, line
            assert "target_url" not in line and "$base" not in line, line
    assert "set -x" not in SCRIPT


def test_json_checks_fail_closed() -> None:
    # `// []` would turn a renamed field into "0 pending" and a passing roles check.
    assert not re.search(r"\s//\s", SCRIPT)
    assert '(.migrations | type) == "array"' in SCRIPT
    assert '(.roles | type) == "array"' in SCRIPT
    history = SCRIPT.split("\n  history)\n", 1)[1].split(";;", 1)[0]
    assert '.local != ""' in history and ".local == .remote" in history
    assert "set -euo pipefail" in SCRIPT
    assert "| tee" not in SCRIPT


def test_environment_check_refuses_weak_tls_and_foreign_urls() -> None:
    check = next(s for s in _steps(MIGRATE) if "name: Environment is configured" in s)
    assert "postgresql://postgres.$TARGET_PROJECT_REF:*" in check
    for mode in ("disable", "allow", "prefer"):
        assert f"*sslmode={mode}*" in check
    assert "^[a-z]{20}$" in check


@pytest.mark.parametrize(
    "needle",
    [
        '"$migrate" plan',
        '"$migrate" apply',
        '"$migrate" history',
        '"$migrate" advisors',
        'run fail "apply (failing migration)"',
        "to_regclass('migrate_contract.partial') is null",
        "supabase_migrations.schema_migrations where version",
        "plan (refused port)",
        "apply (bad URL)",
        'grep -q -F "$core" "$log" || rc=$?',
        '*) fail "leak check could not read the log',
        "pw_rich_url=",
        "$cmd (wrong password)",
        "plan (verify-full, untrusted server)",
        "verify-full failed, but not on TLS",
        "plan (no CA, not local)",
        "::add-mask::",
    ],
)
def test_contract_covers(needle: str) -> None:
    assert needle in CONTRACT


def test_contract_is_the_last_step_of_the_db_job() -> None:
    db_job = CI.split("\n  db:\n", 1)[1].split("\n  images:\n", 1)[0]
    last = db_job.rstrip().rsplit("\n      - ", 1)[1]
    assert "run: .github/scripts/migrate-contract.sh" in last
    assert "if:" not in last and "continue-on-error" not in last


def test_scripts_trigger_the_jobs_that_test_them() -> None:
    filters = CI.split("filters: |", 1)[1].split("\n\n", 1)[0]
    for job in ("api", "db"):
        line = re.search(rf"^\s+{job}: \[(.*)\]$", filters, re.MULTILINE)
        assert line and "'.github/scripts/**'" in line.group(1), job


def test_scripts_are_executable_in_git() -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git not installed")
    out = subprocess.run(  # noqa: S603 (fixed arguments)
        [git, "ls-files", "-s", ".github/scripts"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    modes = dict(
        (line.split("\t", 1)[1], line.split(" ", 1)[0]) for line in out.splitlines() if line
    )
    for name in ("supabase-migrate.sh", "migrate-contract.sh", "install-supabase-cli.sh"):
        assert modes.get(f".github/scripts/{name}") == "100755", name


def test_checks_cannot_be_silently_skipped() -> None:
    # qa mutation pass: these survived string-presence asserts.
    assert 'echo "${SHA256}  $dir/$asset" | sha256sum --check --strict\n' in INSTALLER
    assert '[ "$("$dir/supabase" --version)" = "$VERSION" ] ||' in INSTALLER
    for script in (INSTALLER, SCRIPT, CONTRACT):
        assert not re.search(r"\|\|\s*(true|:)\b", script)
        assert not re.search(r"set\s+-[a-zA-Z]*x|xtrace", script)
    for result in ("plan", "apply"):
        assert f'    jq -e "$push_shape" "$out/{result}.json" > /dev/null || fail' in SCRIPT
        assert f'    jq -e "$no_roles_or_seeds" "$out/{result}.json" > /dev/null \\\n' in SCRIPT
    assert "\nno_roles_or_seeds='(.roles | length) == 0 and (.seeds | length) == 0'\n" in SCRIPT
    advisors = SCRIPT.split("\n  advisors)\n", 1)[1].split(";;", 1)[0]
    assert "--type all --fail-on error\n" in advisors
    assert '  "$@" > "$file" || rc=$?\n' in SCRIPT and '  return "$rc"\n' in SCRIPT


def test_contract_step_runs_the_script_bare() -> None:
    db_job = CI.split("\n  db:\n", 1)[1].split("\n  images:\n", 1)[0]
    last = db_job.rstrip().rsplit("\n      - ", 1)[1]
    assert re.search(r"^\s+run: \.github/scripts/migrate-contract\.sh$", last, re.MULTILINE)


def test_migrate_sets_only_allowed_supabase_variables() -> None:
    allowed = {"SUPABASE_TELEMETRY_DISABLED", "SUPABASE_ENV", "SUPABASE_INTERNAL_IMAGE_REGISTRY"}
    keys = set(re.findall(r"^\s+(SUPABASE_\w+):", MIGRATE, re.MULTILINE))
    assert keys <= allowed, keys - allowed


def test_contract_failures_are_the_expected_ones() -> None:
    assert 'if [ "$expect" = fail ] && [ "$rc" -eq 0 ]; then fail' in CONTRACT
    assert CONTRACT.count("grep -q 'division by zero' \"$work/step.log\" || fail") == 2
    assert "grep -q 'Confirmation required' \"$work/step.log\" || fail" in CONTRACT
    assert 'run fail "apply without --yes (non-local)" push_remote\n' in CONTRACT
    assert '|| fail "a failed migration left its table' in CONTRACT
    assert '|| fail "non-local: a failed migration left its table"' in CONTRACT
    assert "command -v psql > /dev/null ||" in CONTRACT
    assert '[ "$(pending)" = "" ] || fail' in CONTRACT


def test_db_lint_ignores_only_the_image_bug() -> None:
    # CLI 3.8.0's postgres image (17.12.0.012) ships extensions.apply_pg_net_grants calling
    # a function the image lacks. Only that exact message may be ignored: no bare SQLSTATE,
    # no schema filter, fail-on warning kept.
    db_job = CI.split("\n  db:\n", 1)[1].split("\n  images:\n", 1)[0]
    lint = db_job.split("- name: Lint database functions\n", 1)[1].split("\n      - ", 1)[0]
    assert "--level warning --fail-on warning" in lint
    assert re.findall(r"--ignore '([^']*)'", lint) == [
        "42883:function extensions.grant_pg_net_api_access(name, regprocedure[]) does not exist"
    ]
    assert lint.count("--ignore") == 1
    assert "--schema" not in lint and " -s " not in lint
    # The ignored call is Supabase's, never ours.
    for sql in (ROOT / "supabase").rglob("*.sql"):
        assert "grant_pg_net_api_access" not in sql.read_text(encoding="utf-8"), sql.name


def test_contract_changes_the_password_as_superuser_over_stdin() -> None:
    # supabase/postgres 17.12: `postgres` is not a superuser and can't alter its own role.
    # The password goes to psql on stdin (not in any process's arguments), and only the
    # password changes run as supabase_admin; every migrate command uses `postgres`.
    body = CONTRACT.split("set -euo pipefail", 1)[1]
    assert 'printf "alter role postgres with password \'%s\';\\n" "$1" \\\n' in body
    assert 'docker exec -i "$db_container" psql -U supabase_admin' in body
    code = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
    assert code.count("alter role") == 1
    assert code.count("supabase_admin") == 1
    calls = re.findall(r"^set_postgres_password (\S+)$", body, re.MULTILINE)
    assert calls == ['"$pw"', '"$pw_rich"', "postgres"]
    assert body.rstrip().endswith('set_postgres_password postgres\necho "migrate contract: OK"')
    # sec: a quote would turn into a psql syntax error that echoes the statement.
    assert 'case "$1" in *"\'"* | *\\\\*) fail "password must not contain quotes' in body
    assert body.index('case "$1" in') < body.index('printf "alter role')
    # Wrong-password steps must fail on SCRAM, not for another reason.
    assert 'grep -q "password authentication failed" "$work/step.log"' in body
    assert 'admin_url="postgresql://postgres:postgres@' not in body
    assert '"${pw_rich_url//%/%25}"' in body
