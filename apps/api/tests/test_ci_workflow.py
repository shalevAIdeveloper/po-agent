"""Guards the CI hardening in .github/workflows/ci.yml (no YAML dependency on purpose)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CI_WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml"
_PINNED = re.compile(r"^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}$")


@pytest.fixture(scope="module")
def workflow() -> str:
    return CI_WORKFLOW.read_text(encoding="utf-8")


def test_actions_are_pinned_to_commit_shas(workflow: str) -> None:
    refs = re.findall(r"uses:\s*(\S+)", workflow)

    assert refs
    assert [ref for ref in refs if not _PINNED.match(ref)] == []


def test_default_token_permissions_are_read_only(workflow: str) -> None:
    assert re.search(r"^permissions:\n  contents: read\n", workflow, re.MULTILINE)
    assert "write" not in workflow


def test_checkout_does_not_persist_credentials(workflow: str) -> None:
    checkouts = re.findall(
        r"uses: actions/checkout@\S+.*\n\s+with: \{ persist-credentials: false[ ,]", workflow
    )

    assert len(checkouts) == workflow.count("uses: actions/checkout@")


def test_db_job_runs_pgtap_and_integration_tests_with_a_database(workflow: str) -> None:
    db_job = workflow.split("\n  db:\n", 1)[1].split("\n  evals:\n", 1)[0]

    assert "supabase test db" in db_job
    assert re.search(r"INTEGRATION_DATABASE_URL: postgresql://\S+", db_job)
    assert re.search(r"INTEGRATION_API_DATABASE_URL: postgresql://po_api:\S+", db_job)
    for name in ("URL", "PUBLISHABLE_KEY", "SECRET_KEY"):
        assert f"INTEGRATION_SUPABASE_{name}=" in db_job
    # Auth must run for the real-user integration tests; `db start` would start Postgres only.
    excludes = re.search(r"supabase start\s+-x\s+([\w,-]+)", db_job)
    assert excludes, "db job must use `supabase start -x ...`"
    excluded = set(excludes.group(1).split(","))
    assert not excluded & {"gotrue", "kong"}, "auth (gotrue behind kong) must not be excluded"
    assert re.search(r"pytest -m integration\b.*-rs", db_job)


def _started_without(job: str) -> set[str]:
    excludes = re.search(r"supabase start\s+-x\s+([\w,-]+)", job)
    assert excludes, "the job must use `supabase start -x ...`"
    return set(excludes.group(1).split(","))


def test_db_job_starts_storage_and_nothing_else_new(workflow: str) -> None:
    # M1 PR 10 (explicit CI change): storage-api runs for the bucket and policy migrations,
    # pgTAP 09 and the storage upload integration test. Nothing else was added.
    db_job = workflow.split("\n  db:\n", 1)[1].split("\n  images:\n", 1)[0]

    assert _started_without(db_job) == {
        "realtime",
        "imgproxy",
        "mailpit",
        "postgres-meta",
        "studio",
        "edge-runtime",
        "logflare",
        "vector",
        "supavisor",
    }


def _e2e_auth_job(workflow: str) -> str:
    return workflow.split("\n  e2e-auth:\n", 1)[1].split("\n  db:\n", 1)[0]


def test_e2e_auth_job_starts_the_stack_it_needs(workflow: str) -> None:
    # Mailpit stays for the invite/reset e2e. M1 PR 15 (explicit CI change): storage-api
    # runs for the documents e2e (upload → worker → JSON). Nothing else was added.
    e2e_job = _e2e_auth_job(workflow)

    assert _started_without(e2e_job) == {
        "realtime",
        "imgproxy",
        "postgres-meta",
        "studio",
        "edge-runtime",
        "logflare",
        "vector",
        "supavisor",
    }


def test_e2e_auth_job_starts_the_worker(workflow: str) -> None:
    # M1 PR 15 (explicit CI change): Playwright starts the worker with the scripted fake
    # only when E2E_WORKER=1, which this job sets. No LLM key is given to the job.
    e2e_job = _e2e_auth_job(workflow)

    assert re.search(r'^      E2E_WORKER: "1"$', e2e_job, re.MULTILINE)
    assert "LLM_API_KEY" not in e2e_job
    assert "ALLOW_LIVE_LLM" not in e2e_job


REPO = CI_WORKFLOW.parents[2]
STORAGE_PIN = REPO / "supabase" / "storage-api-version"
_PIN_STEP = (
    "printf '%s' \"$(tr -d '[:space:]' < supabase/storage-api-version)\""
    " > supabase/.temp/storage-version"
)
_PIN_RUN = f"        run: |\n          mkdir -p supabase/.temp\n          {_PIN_STEP}\n"
_CHECK_RUN = (
    "        run: |\n"
    "          version=\"$(tr -d '[:space:]' < supabase/storage-api-version)\"\n"
    "          images=\"$(docker ps --format '{{.Image}}')\"\n"
    "          [[ -n \"$version\" && $'\\n'\"$images\"$'\\n' =="
    " *\"/storage-api:$version\"$'\\n'* ]]\n"
)


def test_storage_api_pin_is_the_documented_hosted_version() -> None:
    # 16b (explicit CI change): storage-api runs at the hosted version, not the CLI's
    # default (v1.72.1 for CLI 2.117.0, which hid the v1.112.1 behaviour); ADR 0013 names it.
    version = STORAGE_PIN.read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"v\d+\.\d+\.\d+", version)
    adr = (REPO / "docs" / "decisions" / "0013-worker-identity-queue-storage.md").read_text(
        encoding="utf-8"
    )
    assert f"storage-api pin: `{version}`" in adr


@pytest.mark.parametrize(("job", "next_job"), [("e2e-auth", "db"), ("db", "images")])
def test_every_supabase_start_runs_the_pinned_storage_api(
    workflow: str, job: str, next_job: str
) -> None:
    body = workflow.split(f"\n  {job}:\n", 1)[1].split(f"\n  {next_job}:\n", 1)[0]
    pin = body.index(_PIN_STEP)
    start = body.index("supabase start")
    check = body.index("      - name: storage-api runs the pinned version\n")
    assert pin < start < check
    assert body.count("supabase start") == 1
    # The check step is exactly the check: no `if:`, `|| true`, extra line or fixed version
    # can turn it into a no-op (qa mutants C01, C03-C05, C11).
    step = body[check:].split("\n", 1)[1].split("\n      - ", 1)[0].split("\n      # ", 1)[0]
    step = step.replace("        working-directory: .\n", "", 1)
    assert step + "\n" == _CHECK_RUN
    # And the pin step is exactly the pin.
    pin_step = body.split("      - name: Pin storage-api to the hosted version\n", 1)[1]
    pin_step = pin_step.split("\n      - ", 1)[0].split("\n      # ", 1)[0]
    pin_step = pin_step.replace("        working-directory: .\n", "", 1)
    assert pin_step + "\n" == _PIN_RUN


def test_no_other_job_starts_supabase(workflow: str) -> None:
    assert workflow.count("supabase start") == 2
    assert workflow.count(_PIN_STEP) == 2


def test_every_job_is_covered_by_ci_ok(workflow: str) -> None:
    jobs_section = workflow.split("\njobs:\n", 1)[1]
    # A job header may carry trailing spaces or a comment (`  deploy:  # prod`).
    jobs = set(re.findall(r"^  ([\w-]+):[ \t]*(?:#.*)?\n", jobs_section, re.MULTILINE))
    needs = re.search(r"^  ci-ok:\n(?:.*\n)*?    needs: \[([^\]]+)\]", jobs_section, re.MULTILINE)

    assert needs, "ci-ok must list its needs inline"
    assert {"api", "web", "db", "images"} <= jobs
    assert {job.strip() for job in needs.group(1).split(",")} == jobs - {"ci-ok"}


def _ci_ok_job(workflow: str) -> str:
    return workflow.split("\n  ci-ok:\n", 1)[1]


def _ci_ok_jq_program(workflow: str) -> str:
    match = re.search(r"jq -e '\n(.*?)\n\s*' > /dev/null", _ci_ok_job(workflow), re.DOTALL)
    assert match, "ci-ok must check needs with an inline `jq -e '...'` program"
    return match.group(1)


def test_ci_triggers_only_on_dev_and_main(workflow: str) -> None:
    # The temporary M1 integration branch `m1/engine` was merged (#57) and deleted; PRs
    # and pushes run CI for `dev` and `main` only.
    block = workflow.split("\non:\n", 1)[1].split("\n\n", 1)[0]

    assert "m1/engine" not in block
    assert re.search(
        r"^  pull_request:\n(?:    #.*\n)*"
        r"    types: \[opened, synchronize, reopened, edited\]\n"
        r"    branches: \[dev, main\]$",
        block,
        re.MULTILINE,
    )
    assert re.search(r"^  push:\n    branches: \[dev, main\]$", block, re.MULTILINE)


def test_base_branch_change_re_runs_ci(workflow: str) -> None:
    # sec H1: a ci-ok computed for one base must not stay attached when the PR is
    # retargeted; `edited` fires on a base change. Kept after the m1/engine evals exception
    # ended (PR 9): the path filters still depend on the base.
    block = workflow.split("\non:\n", 1)[1].split("\n  push:\n", 1)[0]
    types = re.search(r"^    types: \[([^\]]+)\]$", block, re.MULTILINE)

    assert types
    assert "edited" in {t.strip() for t in types.group(1).split(",")}


def test_ci_ok_excuses_no_job(workflow: str) -> None:
    # The m1/engine evals exception ended when PR 9 committed the baseline: nothing in
    # ci.yml may excuse a job again, and ci-ok's verdict reads no env or base ref.
    for gone in (
        "EVALS_MAY_FAIL",
        "evals_baseline",
        "id: baseline",
        "baseline.json",
        "GITHUB_BASE_REF",
        "base_ref",
    ):
        assert gone not in workflow, gone
    program = _ci_ok_jq_program(workflow)
    assert "env." not in program
    assert "evals" not in program
    assert " or " not in program.replace(
        '.value.result == "success" or .value.result == "skipped"', ""
    )
    assert "continue-on-error" not in workflow


# The whole job, so an excuse in the shell (`|| true`, `set +e`, an `if:` on the step, a
# second step) fails here too, also where jq is missing (PR 9 `sec` L1).
_CI_OK_JOB = r"""    if: always()
    # Every job must be listed here, or it isn't covered by the required check.
    needs: [changes, api, web, e2e-auth, db, images, evals]
    runs-on: ubuntu-latest
    steps:
      # No job is excused (the m1/engine evals exception ended with the baseline, M1 PR 9).
      - name: All jobs succeeded or were skipped
        env:
          NEEDS: ${{ toJSON(needs) }}
        run: |
          echo "$NEEDS" | jq -r 'to_entries[] | "\(.key): \(.value.result)"'
          echo "$NEEDS" | jq -e '
            .changes.result == "success"
            and (to_entries | all(.value.result == "success" or .value.result == "skipped"))
          ' > /dev/null
"""


def test_ci_ok_job_is_exactly_the_strict_check(workflow: str) -> None:
    assert workflow.endswith("\n  ci-ok:\n" + _CI_OK_JOB)


_ALL_GREEN = {"changes": "success", "api": "success", "web": "skipped", "evals": "success"}


# Skipped only on a dev machine without jq; in CI (`CI=true`) a missing jq fails the test.
@pytest.mark.skipif(
    shutil.which("jq") is None and not os.environ.get("CI"),
    reason="jq not installed locally (CI runners have it)",
)
@pytest.mark.parametrize(
    ("results", "passes"),
    [
        (_ALL_GREEN, True),
        ({**_ALL_GREEN, "evals": "skipped"}, True),
        ({**_ALL_GREEN, "evals": "failure"}, False),  # no exception any more (PR 9)
        ({**_ALL_GREEN, "evals": "cancelled"}, False),
        ({**_ALL_GREEN, "api": "failure"}, False),
        ({**_ALL_GREEN, "db": "failure"}, False),
        ({**_ALL_GREEN, "changes": "failure"}, False),
        ({**_ALL_GREEN, "changes": "skipped"}, False),
        ({k: v for k, v in _ALL_GREEN.items() if k != "changes"}, False),
    ],
)
@pytest.mark.parametrize("old_flag", [None, "true"])
def test_ci_ok_verdicts(
    workflow: str, results: dict[str, str], passes: bool, old_flag: str | None
) -> None:
    # `old_flag`: the removed exception's variable set in the env must change nothing.
    needs = json.dumps({job: {"result": result} for job, result in results.items()})
    jq = shutil.which("jq")
    assert jq
    env = {k: v for k, v in os.environ.items() if k != "EVALS_MAY_FAIL"}
    if old_flag is not None:
        env["EVALS_MAY_FAIL"] = old_flag
    proc = subprocess.run(  # noqa: S603 - fixed jq binary, program from our own workflow
        [jq, "-e", _ci_ok_jq_program(workflow)],
        input=needs,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert (proc.returncode == 0) is passes, proc.stderr


_EVALS_COMMAND = "uv run python -m evals.run --replay --fail-on-regression"


def _evals_job(workflow: str) -> str:
    return workflow.split("\n  evals:\n", 1)[1].split("\n  ci-ok:\n", 1)[0]


def test_evals_job_uses_no_secret(workflow: str) -> None:
    # Owner decision Q9: CI evals replay recordings; no key, no network (M1 PR 0b).
    job = _evals_job(workflow)

    assert "secrets." not in job
    assert "LLM_API_KEY" not in job
    assert "vars." not in job
    assert "github.token" not in job
    assert "permissions:" not in job  # inherits the read-only default, nothing more
    # No env at any level of the job (job, step, or a nested block); sec L4.
    assert not re.search(r"^\s*env:", job, re.MULTILINE)
    # Nor one at workflow level, which every job would inherit.
    assert not re.search(r"^env:", workflow, re.MULTILINE)


def test_evals_job_runs_a_strict_replay(workflow: str) -> None:
    job = _evals_job(workflow)
    runs = re.findall(r"^      - run: (.+)$", job, re.MULTILINE)

    assert runs == ["uv sync --frozen", _EVALS_COMMAND]
    assert "continue-on-error" not in job
    assert "|| true" not in job
    assert (
        "    if: needs.changes.outputs.evals == 'true' && github.event_name == 'pull_request'\n"
    ) in job
    assert "    needs: changes\n" in job


def test_evals_path_filter_covers_the_engine_and_the_workflows(workflow: str) -> None:
    changes_job = workflow.split("\n  changes:\n", 1)[1].split("\n  api:\n", 1)[0]
    matches = re.findall(r"^            evals: \[([^\]]*)\]$", changes_job, re.MULTILINE)

    assert len(matches) == 1
    paths = [p.strip().strip("'") for p in matches[0].split(",")]
    assert len(paths) == len(set(paths))
    assert set(paths) == {
        "apps/api/app/prompts/**",
        "apps/api/app/extraction/**",
        "apps/api/app/llm/**",
        "apps/api/evals/**",
        # Q-PR8-7: a dependency bump can change the request text and so every fingerprint.
        "apps/api/pyproject.toml",
        "apps/api/uv.lock",
        # G2 (M1 PR 8): a workflow change re-runs the replay.
        ".github/workflows/**",
    }


def test_ci_does_not_depend_on_the_live_eval_workflow(workflow: str) -> None:
    # evals-live is manual and holds the key; it is never a PR check (M1 PR 8, D8).
    assert "evals-live" not in workflow


def test_evals_stays_a_required_part_of_ci_ok(workflow: str) -> None:
    needs = re.search(r"^  ci-ok:\n(?:.*\n)*?    needs: \[([^\]]+)\]", workflow, re.MULTILINE)

    assert needs
    assert "evals" in {job.strip() for job in needs.group(1).split(",")}


def test_images_job_builds_and_smoke_tests_the_deploy_images(workflow: str) -> None:
    images_job = workflow.split("\n  images:\n", 1)[1].split("\n  evals:\n", 1)[0]

    assert "bash .github/scripts/smoke-images.sh" in images_job
    assert "pnpm typecheck" in images_job
    # Deploy-relevant paths must trigger it, including the IaC file.
    assert re.search(r"images: \[.*'apps/api/\*\*'.*'apps/web/\*\*'.*'\.railway/\*\*'", workflow)


def test_db_job_gives_the_worker_role_its_own_local_url(workflow: str) -> None:
    # M1 PR 11 (explicit CI change): tests/worker/test_org_scope_integration.py and the
    # tools' po_worker integration tests log in as the real po_worker (roles.sql value).
    db_job = workflow.split("\n  db:\n", 1)[1].split("\n  images:\n", 1)[0]

    assert (
        "          INTEGRATION_WORKER_DATABASE_URL: "
        "postgresql://po_worker:po_worker_local_only@127.0.0.1:54322/postgres\n"
    ) in db_job
    assert db_job.count("INTEGRATION_WORKER_DATABASE_URL") == 1


def test_images_job_runs_the_railway_iac_tests_after_the_typecheck(workflow: str) -> None:
    # M1 PR 11 (explicit CI change, Q-PR11-8): node --test over the evaluated railway.ts.
    images_job = workflow.split("\n  images:\n", 1)[1].split("\n  evals:\n", 1)[0]
    step = (
        "      - name: Railway IaC tests\n"
        "        working-directory: .railway\n"
        "        run: pnpm test\n"
    )

    assert step in images_job
    assert images_job.index("pnpm typecheck") < images_job.index(step)
    assert "continue-on-error" not in images_job
    assert "|| true" not in images_job
    package = json.loads((CI_WORKFLOW.parents[2] / ".railway" / "package.json").read_text("utf-8"))
    assert package["scripts"]["test"] == "node --test railway.test.ts"


def test_runs_on_deploy_branches_are_never_cancelled(workflow: str) -> None:
    # Railway deploys a dev push only after its CI passed (checkSuites); a cancelled
    # run would skip that commit's deploy for good (sec, PR #12).
    concurrency = re.search(r"^concurrency:\n((?:  .*\n)+)", workflow, re.MULTILINE)

    assert concurrency
    assert re.search(
        r"^  cancel-in-progress: \$\{\{ github\.event_name == 'pull_request' \}\}$",
        concurrency.group(1),
        re.MULTILINE,
    )


def test_every_push_gets_a_ci_run(workflow: str) -> None:
    # No workflow-level path filters: Railway's checkSuites gate needs a CI suite on
    # every dev push, or it deploys without waiting (sec, PR #12).
    block = workflow.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    triggers = [line for line in block.splitlines() if not line.lstrip().startswith("#")]

    assert "  push:" in triggers
    assert not [line for line in triggers if "paths" in line]


def test_web_job_checks_generated_api_types_are_committed_and_current(workflow: str) -> None:
    web_job = workflow.split("\n  web:\n", 1)[1].split("\n  db:\n", 1)[0]

    assert "git ls-files --error-unmatch src/lib/api/schema.d.ts" in web_job
    assert "pnpm gen:api" in web_job
    assert "git status --porcelain -- src/lib/api/schema.d.ts" in web_job


# --- evals-live.yml: the manual live eval (M1 PR 8, D8) -------------------------------

LIVE_WORKFLOW = CI_WORKFLOW.with_name("evals-live.yml")
PR_TEMPLATE = CI_WORKFLOW.parents[1] / "pull_request_template.md"


@pytest.fixture(scope="module")
def live() -> str:
    return LIVE_WORKFLOW.read_text(encoding="utf-8")


def _code_lines(text: str) -> list[str]:
    """Lines that are not YAML comments (a `#` inside a value stays)."""
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def _live_steps(live: str) -> list[str]:
    steps = live.split("\n    steps:\n", 1)[1]
    return ["      - " + s for s in re.split(r"^      - ", steps, flags=re.MULTILINE)[1:]]


def _run_scripts(text: str) -> list[str]:
    """Every `run:` value: inline, or a block scalar (all lines indented below the key)."""
    lines = text.splitlines()
    scripts = []
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)(?:- )?run: (.+)$", line)
        if not m:
            continue
        if m.group(2).strip() not in ("|", "|-", ">", ">-"):
            scripts.append(m.group(2))
            continue
        indent = len(m.group(1))
        body = []
        for nxt in lines[i + 1 :]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                break
            body.append(nxt)
        scripts.append("\n".join(body))
    return scripts


def test_live_workflow_is_dispatch_only(live: str) -> None:
    block = live.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    triggers = re.findall(r"^  ([\w-]+):", block, re.MULTILINE)
    inputs = re.findall(r"^      ([\w-]+):$", block, re.MULTILINE)

    assert triggers == ["workflow_dispatch"]
    assert inputs == ["record", "max_cost_usd", "cases"]
    assert re.findall(r"^on:", live, re.MULTILINE) == ["on:"]
    code = "\n".join(_code_lines(live))
    for trigger in ("pull_request", "push", "workflow_run", "workflow_call", "schedule"):
        assert trigger not in code


def test_live_workflow_permissions_are_exactly_contents_read(live: str) -> None:
    assert re.search(r"^permissions:\n  contents: read\n\n", live, re.MULTILINE)
    assert live.count("permissions:") == 1
    assert "write" not in "\n".join(_code_lines(live))


def test_live_workflow_has_one_job_in_the_evals_environment(live: str) -> None:
    jobs = live.split("\njobs:\n", 1)[1]

    assert re.findall(r"^  ([\w-]+):", jobs, re.MULTILINE) == ["live"]
    # A literal: no expression may pick another environment (and its secrets).
    assert re.findall(r"^\s*environment:.*$", live, re.MULTILINE) == ["    environment: evals"]


def test_live_workflow_is_owner_only(live: str) -> None:
    guard = (
        "    if: github.actor == github.repository_owner "
        "&& github.triggering_actor == github.repository_owner\n"
    )
    assert guard in live.split("\n  live:\n", 1)[1].split("\n    steps:\n", 1)[0]


def test_live_runs_are_serial_and_never_cancelled(live: str) -> None:
    assert re.search(
        r"^concurrency:\n  group: evals-live\n  cancel-in-progress: false\n", live, re.MULTILINE
    )
    assert "    timeout-minutes: 90\n" in live
    assert re.search(r"^defaults:\n  run:\n(?:    #.*\n)*    shell: bash\n", live, re.MULTILINE)


def test_live_secret_is_only_in_the_eval_step_env(live: str) -> None:
    code = "\n".join(_code_lines(live))

    assert code.count("secrets.") == 1
    assert [line for line in _code_lines(live) if "LLM_API_KEY" in line] == [
        "          LLM_API_KEY: ${{ secrets.LLM_API_KEY }}"
    ]
    assert "secrets: inherit" not in code
    # No env at workflow or job level, which every step would inherit.
    assert not re.search(r"^(  )?(    )?env:", live, re.MULTILINE)
    with_secret = [s for s in _live_steps(live) if "secrets." in s]
    assert len(with_secret) == 1
    step = with_secret[0]
    assert step.startswith("      - name: Live eval\n        env:\n")
    env = step.split("\n        env:\n", 1)[1].split("\n        run: |\n", 1)[0]
    assert "          LLM_API_KEY: ${{ secrets.LLM_API_KEY }}" in env.splitlines()
    assert "          LLM_PROVIDER: anthropic" in env.splitlines()


def test_live_expressions_never_reach_a_script(live: str) -> None:
    scripts = _run_scripts(live)

    assert len(scripts) == 3  # uv sync, the checkout check, the live eval
    assert [s for s in scripts if "${{" in s] == []
    # Every expression is a plain env value of the eval step (inputs reach bash via env).
    exprs = [line for line in _code_lines(live) if "${{" in line]
    allowed = re.compile(r"^          [A-Z_]+: \$\{\{ (secrets|vars|inputs)\.[A-Za-z_]+ \}\}$")
    assert exprs
    assert [line for line in exprs if not allowed.match(line)] == []


def test_live_actions_are_pinned_and_checkout_keeps_no_credentials(live: str) -> None:
    refs = re.findall(r"uses:\s*(\S+)", live)

    assert len(refs) == 4
    assert [ref for ref in refs if not _PINNED.match(ref)] == []
    checkouts = re.findall(
        r"uses: actions/checkout@\S+.*\n\s+with: \{ persist-credentials: false \}", live
    )
    assert len(checkouts) == live.count("uses: actions/checkout@") == 1


def test_live_eval_command_is_live_and_confirmed_and_never_private(live: str) -> None:
    script = _run_scripts(live)[-1]

    assert "include-private" not in live
    assert "--fail-on-regression" not in live
    assert "--write-baseline" not in live
    assert 'args=(--live --yes --max-cost-usd "$MAX_COST_USD")' in script
    assert script.rstrip().endswith(
        'uv run --no-sync python -m evals.run "${args[@]}" | tee -a "$GITHUB_STEP_SUMMARY"'
    )
    assert "continue-on-error" not in live
    assert "|| true" not in live


def test_live_checkout_has_no_private_fixtures_or_recordings(live: str) -> None:
    steps = _live_steps(live)
    names = [re.match(r"      - name: (.+)", s) for s in steps]
    check = "No private fixtures or recordings in the checkout"
    idx = [i for i, m in enumerate(names) if m and m.group(1) == check]
    eval_idx = [i for i, m in enumerate(names) if m and m.group(1) == "Live eval"]

    assert len(idx) == 1
    step = steps[idx[0]]
    # `sec` L2: private fixtures and private recordings are refused always; a committed
    # `recordings/` (PR 9 on) only when this run would record into it. The input reaches
    # the script through the step's env, never as an expression.
    # (A comment line before the next step belongs to this chunk: hence startswith.)
    assert step.startswith(
        f"      - name: {check}\n"
        "        env:\n"
        "          RECORD: ${{ inputs.record }}\n"
        "        run: |\n"
        # A failing command before `&&` never trips `-e`: the explicit exit does.
        "          test ! -e evals/fixtures/private && test ! -e evals/recordings/private"
        " || exit 1\n"
        '          if [ "$RECORD" = "true" ] && [ -e evals/recordings ]; then\n'
        '            echo "::error::evals/recordings exists: record into a clean checkout"\n'
        "            exit 1\n"
        "          fi\n"
    )
    assert "secrets." not in step
    assert len(eval_idx) == 1
    assert idx[0] < eval_idx[0]


def test_live_eval_never_re_locks_or_syncs_with_the_secret(live: str) -> None:
    # `sec` L1: the dependencies are installed from the lock before the secret is in any
    # env; the step with the key runs them as installed (`--no-sync`: no lock, no sync).
    steps = _live_steps(live)
    sync = [i for i, s in enumerate(steps) if s.startswith("      - run: uv sync --frozen\n")]
    with_secret = [i for i, s in enumerate(steps) if "secrets." in s]

    assert len(sync) == 1 and len(with_secret) == 1
    assert sync[0] < with_secret[0]
    script = _run_scripts(live)[-1]
    assert re.findall(r"\buv [a-z].*", script) == [
        'uv run --no-sync python -m evals.run "${args[@]}" | tee -a "$GITHUB_STEP_SUMMARY"'
    ]
    assert [s for s in _run_scripts(live) if re.search(r"\buv (sync|lock|add|pip)\b", s)] == [
        "uv sync --frozen"
    ]


_CHECKOUT_CASES = [
    # (files present, RECORD, exit code)
    ((), "false", 0),
    ((), "true", 0),
    (("evals/recordings/run.json",), "false", 0),
    (("evals/recordings/run.json",), "true", 1),
    (("evals/recordings/private/x/c.json",), "false", 1),
    (("evals/recordings/private/x/c.json",), "true", 1),
    (("evals/fixtures/private/x/source.pdf",), "false", 1),
    (("evals/fixtures/private/x/source.pdf",), "true", 1),
]


# Runs the real check. Skipped on Windows, where `bash` may be WSL's.
@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX bash (CI runners have it)")
@pytest.mark.parametrize(("paths", "record", "code"), _CHECKOUT_CASES)
def test_live_checkout_check_refuses_private_data_and_recordings_only_when_recording(
    live: str, tmp_path: Path, paths: tuple[str, ...], record: str, code: int
) -> None:
    bash = shutil.which("bash")
    assert bash
    for rel in paths:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("{}", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 - fixed bash, script from our own workflow
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", _run_scripts(live)[1]],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "RECORD": record},
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == code, proc.stdout + proc.stderr


def test_live_artifacts_never_include_private_recordings(live: str) -> None:
    uploads = [s for s in _live_steps(live) if "uses: actions/upload-artifact@" in s]

    assert len(uploads) == 2
    report, recordings = uploads
    assert report.startswith("      - if: always()\n")
    assert "          path: apps/api/evals/reports/\n" in report
    assert "recordings" not in report
    assert "retention-days: 14" in report
    assert recordings.startswith("      - if: success() && inputs.record\n")
    assert (
        "          path: |\n"
        "            apps/api/evals/recordings/\n"
        "            !apps/api/evals/recordings/private/**\n"
    ) in recordings
    assert "if-no-files-found: error" in recordings
    assert "retention-days: 7" in recordings


_LIVE_SCRIPT_CASES = [
    ({"MAX_COST_USD": "5", "RECORD": "false", "CASES": ""}, 0, "--live --yes --max-cost-usd 5"),
    (
        {"MAX_COST_USD": "2.5", "RECORD": "true", "CASES": "pdf_basic  eml_two"},
        0,
        "--live --yes --max-cost-usd 2.5 --record --case=pdf_basic --case=eml_two",
    ),
    ({"MAX_COST_USD": "5", "RECORD": "yes", "CASES": ""}, 0, "--live --yes --max-cost-usd 5"),
    ({"MAX_COST_USD": "200", "RECORD": "false", "CASES": ""}, 2, None),
    ({"MAX_COST_USD": "5; id", "RECORD": "false", "CASES": ""}, 2, None),
    ({"MAX_COST_USD": "", "RECORD": "false", "CASES": ""}, 2, None),
    ({"MAX_COST_USD": "5", "RECORD": "false", "CASES": "a$(id)"}, 2, None),
    ({"MAX_COST_USD": "5", "RECORD": "false", "CASES": "--include-private"}, 2, None),
    ({"MAX_COST_USD": "5", "RECORD": "false", "CASES": "ok -x"}, 2, None),
]


# Runs the real script with a stub `uv`. Skipped on Windows, where `bash` may be WSL's.
@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX bash (CI runners have it)")
@pytest.mark.parametrize(("env", "code", "argv"), _LIVE_SCRIPT_CASES)
def test_live_script_validates_inputs_and_builds_the_arguments(
    live: str, tmp_path: Path, env: dict[str, str], code: int, argv: str | None
) -> None:
    bash = shutil.which("bash")
    assert bash
    stub = tmp_path / "bin" / "uv"
    stub.parent.mkdir()
    # Records every argument `uv` gets: `run --no-sync python -m evals.run` and the runner's.
    stub.write_text('#!/bin/sh\necho "$*" > "$ARGV_FILE"\n', encoding="utf-8")
    stub.chmod(0o755)
    argv_file = tmp_path / "argv"
    proc = subprocess.run(  # noqa: S603 - fixed bash, script from our own workflow
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", _run_scripts(live)[-1]],
        env={
            "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "ARGV_FILE": str(argv_file),
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == code, proc.stdout + proc.stderr
    if argv is None:
        assert not argv_file.exists()
    else:
        uv_argv = argv_file.read_text(encoding="utf-8").strip()
        assert uv_argv == f"run --no-sync python -m evals.run {argv}"


def test_pr_template_asks_for_the_live_eval_on_prompt_or_model_changes() -> None:
    # Q9 / Q-PR8-9: a prompt or model change links its evals-live run and baseline diff.
    template = PR_TEMPLATE.read_text(encoding="utf-8")

    assert (
        "- [ ] Prompt or model change: link to the evals-live run and the baseline diff "
        "(N/A otherwise)\n"
    ) in template
