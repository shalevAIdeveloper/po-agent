# Runbook — Railway (dev now, production at P1)

Three services in one Railway project `po-agent`, environment `dev`: `web` (Next.js), `api` (FastAPI) and `worker` (same image as the API). Design: ADR 0008. Infrastructure: `.railway/railway.ts`.

Nothing in Railway is created, changed or deployed without the owner approving the exact command or plan first.

## Costs (checked 2026-11-09, railway.com/pricing)
- **Hobby:** $5/month, includes $5 of usage. Usage: RAM ≈ $10 per GB-month, CPU ≈ $20 per vCPU-month, egress $0.05/GB.
- Expected for dev (3 mostly idle services, ~0.4–0.6 GB RAM): **about $5–8/month in total**.
- Owner sets a usage limit in Workspace → Usage (e.g. $10, alert at $7).

## 1. Owner (once, in the browser)
1. Workspace → Billing: **Hobby**.
2. Workspace → Usage: usage limit + alert.
3. GitHub: install the **Railway** GitHub app with access to **`po-agent` only** (needed before autodeploy, step 6).
4. `railway login` in your own terminal; check with `railway whoami`.
5. Project → Settings → Environments: **PR Environments off** and **Bot PR Environments off**. Railway creates those environments itself (`railway.ts` can't refuse them), copies `dev`'s variables into them (incl. `DATABASE_URL`) and deploys PR branches that haven't passed `ci-ok`. Recheck after §6. When PR Environments is off, the tab shows an **Enable PR Environments** button and no Bot PR Environments toggle at all (seen 2026-12-22): that state counts as both off.

## 2. Project and environment (Claude, after approval)
```powershell
railway init --name po-agent           # creates the project; default environment is "production"
# Rename the default environment to "dev" in the dashboard (Project → Settings → Environments),
# or create "dev" and delete the empty "production". production is added at P1.
railway link --project po-agent --environment dev
```

## 3. Services from `.railway/railway.ts` (Claude, after approval)
```powershell
cd .railway; pnpm install --frozen-lockfile
railway config plan                     # read every line; values are redacted
# owner approves this exact plan, then:
railway config apply
```
Then generate the Railway domains (not in source): `railway domain --service api` and `railway domain --service web`. The references `${{api.RAILWAY_PUBLIC_DOMAIN}}` / `${{web.RAILWAY_PUBLIC_DOMAIN}}` in `railway.ts` resolve to them.

## 4. Secrets (owner, in the dashboard — never in chat)
| Service | Variable | Value |
|---|---|---|
| `api` | `DATABASE_URL` | `po_api` via the **session pooler**: `postgresql://po_api.<project-ref>:<password>@<pooler-host>:5432/postgres?sslmode=require` (Supabase → Connect → Session pooler; the user is `po_api.<project-ref>`) |
| `api` | `DATABASE_CA_CERT` | The Supabase CA certificate (Dashboard → Database Settings → SSL Configuration → Download certificate), pasted as text including the `BEGIN/END CERTIFICATE` lines. Public, not a secret; never committed (certificates stay out of the repo and the upload). The API refuses to start without it outside local and connects with TLS verify-full (chain + hostname) |
| `web` | `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` | `sb_publishable_…` of the same project (public, but set here so it is never mistaken for the secret key) |

`worker.DATABASE_CA_CERT` is a reference to the `api` variable; nothing to set. Before the first deploy, check the pooler with the same CA: `uv run python -m tools.check_api_role --ca-file <downloaded .crt>` (verify-full). If that fails, stop: the API would fail the same way.

### 4a. M1 variables (declared by M1 PR 11 and PR 16a)
PR 11 and PR 16a declare these in `.railway/railway.ts`; `.railway/railway.test.ts` (and `apps/api/tests/test_railway_values.py` for the values) pin them. **Two api values are set by hand before the merge** (§8.1 steps 6–7: the M1 api refuses to start without them); the worker's are set in 16b, after the final `m1/engine → dev` merge, `migrate` applied and the `po_worker` password set (`supabase-project.md` §4b). The order is §8.

| Service | Variable | Kind | Value |
|---|---|---|---|
| `worker` | `DATABASE_URL` | `preserve()`, owner | **Its own**: `po_worker` via the session pooler, `postgresql://po_worker.<project-ref>:<password>@<pooler-host>:5432/postgres?sslmode=require`. No longer a reference to the api's |
| `worker` | `SUPABASE_SECRET_KEY` | `preserve()`, owner, **`dev` only** | `sb_secret_…` of `po-agent-dev` (Storage reads, pilot gate P4). Declared only for `dev`; under `APP_ENV=prod` the worker and the API refuse to start with it |
| `worker` | `LLM_API_KEY` | `preserve()`, owner, **worker only** | A dedicated key from the dev workspace (spend cap). Never on `api` or `web` |
| `worker` | `LLM_PROVIDER`, `LLM_EXTRACTION_MODEL`, `LLM_MAPPING_MODEL` | literals | `anthropic` and the model ids of `apps/api/evals/baseline.json` (a test fails if they differ) |
| `worker` | `EXTRACTION_ENABLED` | literal | `"true"` from 16b step 9 (§8.2). `"false"` is the kill switch: the worker makes no query and no call |
| `worker` | `LLM_EFFORT`, `LLM_MAX_OUTPUT_TOKENS` | literals (16a) | `medium`, `16000`: the values of `apps/api/evals/run.json`, so the deployed worker matches the eval condition (a test fails if they differ) |
| `worker` | `EXTRACTION_DAILY_COST_LIMIT_USD` | literal (16a) | `"5"`: the org's daily model spend cap in USD (ADR 0014). Required once extraction is on (else exit 7) |
| `api` | `SUPABASE_PUBLISHABLE_KEY` | `preserve()`, owner, **set before the merge** | `sb_publishable_…` of the same project (public; preserved so it is never confused with the secret key) |
| `api` | `EXTRACTION_DAILY_LIMIT_PER_ORG` | literal (16a), **set by hand before the merge** | `"200"` uploads per org per day. The same value is typed by hand first (§8.1), so the post-merge apply changes nothing |

Not declared on purpose: `STORAGE_BUCKET` (a constant in `app/storage.py`, pinned to the migrations), `WORKER_LEASE_SECONDS` (the code default), `ALLOW_LIVE_LLM` / `LLM_FAKE_SCRIPT` (local only), any `ANTHROPIC_*` or `*JWT_SECRET` (refused at startup). A test fails if one appears.

**`preserve()` keeps whatever is there.** After 16b's `config apply`, the worker's `DATABASE_URL` still holds the old reference to the api's `po_api` URL (plan Q-PR11-11). So in 16b, **right after `config apply` and before anything else**, set the worker's `DATABASE_URL` to the `po_worker` string; then read the worker's deploy logs (`worker.process` with a non-shell parent, no `worker.not_exec`, no restart loop; m1.md PR 16b); then the other three secrets; then `check_api_role --role po_worker`. A `preserve()` variable that doesn't exist yet: read what the plan shows for it before apply (plan R4).

## 5. First deploy by upload, before the merge (Claude, after approval)
Upload from a **clean worktree of the PR's commit**: it contains only tracked files, so a local `.env`, key or `node_modules` cannot be uploaded even if an ignore rule were missed. The `.railwayignore` files (repo root and `apps/*/`) are a second layer.
```powershell
git worktree add ..\po-agent-deploy <PR head commit>     # detached, tracked files only
cd ..\po-agent-deploy
railway link --project <project id> --environment dev    # the worktree has its own link
```
Print the exact upload list and check it both ways: it must **not** contain `.env*`, keys/certs, `supabase/roles.sql`, `node_modules`, `tools/`, `tests/`, `evals/`, and it **must** contain the code the build needs (for web: all of `src/`, including `src/lib/supabase/`). The owner sees it before the upload:
```bash
# Git Bash, from the worktree root; approximates Railway's filter: .gitignore + root and
# per-app .railwayignore (the same model as apps/api/tests/test_railway_upload.py)
for app in apps/api apps/web; do
  cat .railwayignore "$app/.railwayignore" > "$TEMP/railwayignore-combined"
  all=$(find "$app" -type f | sort)
  comm -23 <(printf '%s\n' "$all") \
    <(printf '%s\n' "$all" | git -c core.excludesFile="$TEMP/railwayignore-combined" check-ignore --no-index --stdin | sort)
done
```
Then, from the worktree. The path must be **absolute** (a relative one fails with "prefix not found"):
```powershell
railway --version                                  # IaC needs ≥ 5.42.1 (0.5c used 5.71.0)
railway up C:\dev\po-agent-deploy\apps\api --service api --environment dev --detach -m "0.5c first deploy"
railway up C:\dev\po-agent-deploy\apps\api --service worker --environment dev --detach -m "0.5c first deploy"
railway up C:\dev\po-agent-deploy\apps\web --service web --environment dev --detach -m "0.5c first deploy"
railway deployment list --service api --json     # follow the deployment id until SUCCESS
railway unlink                                     # still in the worktree
cd ..\po-agent; git worktree remove ..\po-agent-deploy
```
A deploy counts only when that deployment reports `SUCCESS` (not when the upload returns).

**After §6 this section is not used:** with autodeploy on, `railway up` would put code that hasn't passed CI into `dev` (and the next push silently replaces it). Use it again only after the Undo in §6. Rollback = Redeploy of an earlier deployment (Notes).

**Ignore rules are gitignore syntax.** A pattern like `supabase/` (no leading `/`) matches a folder of that name at *any* depth. In 0.5c it silently dropped `apps/web/src/lib/supabase/` and the web build failed with `Module not found '@/lib/supabase/proxy'`. Root-only folders in the root `.railwayignore` are therefore anchored (`/supabase/`, `/docs/`, …). `apps/api/tests/test_railway_upload.py` checks the rules against the tracked files in CI.

**`railway config plan/apply` on Windows with the npm-installed CLI:** the IaC SDK runs `railway --version` itself and fails on the npm `.cmd` shim ("requires CLI 5.42.1"). Point it at the real binary for that shell: `$env:_ = "$env:APPDATA\npm\node_modules\@railway\cli\bin\railway.exe"` and call that exe directly.

## 6. Autodeploy from `dev` (after the PR is merged)
Small PR: `GITHUB_AUTODEPLOY = true` in `.railway/railway.ts` → CI green → merge → `config plan` **from `dev`** (must match the plan shown in the PR) → owner approves → apply. Apply only after the merge: before it, Railway would track `dev` while `dev`'s file still says `false`, and the next plan from `dev` would try to undo it. From then on a push to `dev` deploys each service whose watch paths changed, only after the GitHub Actions runs on that commit passed (`checkSuites`: CI incl. `ci-ok`, and `migrate` when it runs — a failed migration blocks the deploy). Not literally *every* check suite: on 2026-11-12 a suite of the `claude` GitHub app stayed `queued` with no runs on the commit and Railway deployed anyway after CI completed — so the gate is our Actions workflows, and a check that must gate deploys has to be an Actions job (or `ci-ok`'s needs).

**Right after apply:**
- Connecting the repo may deploy `dev`'s head right away, possibly without waiting for CI. Treat it as a deploy: each service reaches `SUCCESS`, then §7.
- `config plan` should show 0 changes. Before apply it already showed `build.builder` (null → `DOCKERFILE`) and `deploy.restartPolicyType` (null → `ON_FAILURE`) on all three services. If they still show, don't wave them through: check the latest build log of each service (it must build from the Dockerfile) and Service → Settings (builder Dockerfile, restart policy On Failure). Only when both are right, record them here as a known display-only diff.
  - **Known display-only diff (verified 2026-11-11, after the apply of PR #12):** every plan shows these 6 lines (`build.builder` and `deploy.restartPolicyType` on api, worker, web) although the services use them: build logs show `load build definition from apps/<app>/Dockerfile` with the app folder as build context (`COPY pyproject.toml` / `COPY package.json` resolve there; the repo root has neither), and the owner saw restart policy On Failure (5 retries) on all three in the dashboard. Railway reports these defaults as `null`. Any *other* line in a plan, or these fields changing to something else, is real and must be read.
- Project → Settings → Environments: PR Environments and Bot PR Environments still off (§1).

**Mandatory gate check on the first autodeploy** (the first merge to `dev` that touches a watched path; changes only under `.railway/` or `docs/` match no watch pattern and deploy nothing, this PR's own merge included). While CI runs on that commit, the service's new deployment must show **WAITING**; it may start building only after `ci-ok` completed, and must then reach **SUCCESS**. Services whose paths didn't change get no deployment. Record what you saw (deployment id, WAITING seen, CI finish time vs. build start) in `docs/progress.md`. If it builds while CI is still running, the gate doesn't work: emergency stop (below) and fix before any other merge to `dev`.
- **Done 2026-11-12 (PR #13, `0f83202`): passed.** All three deployments were WAITING from creation (09:02:09Z) through the whole CI run; `ci-ok` completed success 09:05:33Z (run 09:05:34Z); worker INITIALIZING first seen 09:05:37Z, first build-log lines api 09:05:44Z / web 09:05:43Z (worker reused the build, container 09:05:54Z); all SUCCESS ~09:06Z. Details in `docs/progress.md`.
- **When watching a gate yourself:** the `ci-ok` check run exists only once all its needs finished (before that it is *absent*, not pending). Read CI status **after** reading the deployments in the same round, and re-read it before calling a bypass, otherwise a few-seconds-old CI status looks like one. In Windows PowerShell 5.1 don't pass a `--jq` filter containing double quotes to `gh` (PS strips them, the query fails, and a fallback value hides it — this caused a false ALERT on 2026-11-12); parse the JSON with `ConvertFrom-Json`, and treat a failed query as "unknown", never as "absent". Use the deployment's build-log timestamps (`railway logs <id> --service <s> --build --json`) to compare with `ci-ok`'s `completed_at`.

**When a deploy is skipped** (CI or `migrate` failed on that commit): after the fix is merged, its commit may touch no watched path (e.g. a migration-only fix), so the skipped code never deploys. Check each service's latest deployment against `dev`'s head; if one is behind, Railway → service → **Deploy latest commit**, then `SUCCESS` and §7. CI runs on `dev` are never cancelled (`cancel-in-progress` is PR-only in `ci.yml`), so a quick follow-up merge can't skip a deploy that way.

**Merge = deploy.** Only the owner merges PRs to `dev` (CLAUDE.md).

**Emergency stop:** Railway → each service → Settings → Source → **Disconnect** (stops new deploys at once; running deployments keep running). Then the Undo PR, so the next plan is clean.

**Undo:** set the flag back to `false` in a PR, plan, apply (services lose their GitHub source; deploy with `railway up` again, §5).

## 7. Verify
- `curl https://<api-domain>/health` → `{"status":"ok"}`; `/docs` → 404.
- `https://<web-domain>/healthz` → `{"status":"ok"}`; the home page shows "API is up".
- `railway logs --service worker --lines 50`: since M1, `worker.process` (a non-shell parent) and then, with extraction off, `worker.disabled`; `worker.started` only once `EXTRACTION_ENABLED` is `true`. Never `worker.not_exec` or a restart loop (§8.2 step 1).
- A18 (before any real invite goes through the cloud domain): request `https://<web-domain>/auth/confirm?token_hash=test-not-a-token&type=invite`, then check `railway logs --service web --http` (and the dashboard HTTP logs) for whether the query string is recorded. Record the result in `docs/progress.md` (A18).
- Supabase Auth (A14): `site_url` and redirect URLs point at the web domain (`supabase-project.md` §5).
- Cloud sign-in: invite yourself (`invite-pilot-user.md`), set a password, create an org, see it in `/app`.

### Rate limit check (A13, ADR 0009)
After the first deploy of the limiter, after any change to `apps/web/src/lib/rate-limit/` or `lib/auth/rate-limits.ts`, and after Railway networking changes (custom domain, CDN). From the owner's machine (no account, no email; Auth sees 10 failed verifications):
```powershell
cd C:\dev\po-agent\apps\web
$env:DEPLOYED_WEB_URL="https://web-dev-3fce.up.railway.app"; pnpm test:deployed
```
- **Pass:** 11 attempts, each with a different forged `X-Real-IP` / `X-Forwarded-For`; 1–10 say "expired" (answered by Auth), the 11th is refused **by our limiter** (`[app limit]`). The forged headers didn't create new buckets.
- **Fail, 11th says "expired":** the forged header was trusted, so the per-IP limits can be dodged. Pilot gate A13 is open again; stop and fix before inviting anyone.
- **Fail fast, "Attempt 1 was already refused":** this IP used its budget in the last 5 minutes (an earlier run, or another device behind the same public IP — mobile carriers put many phones behind one shared address). Wait 5 minutes and re-run.
- **Fail, an early attempt says "Too many" without `[app limit]`:** Auth's own shared bucket was busy. Wait and re-run.
- The test prints `run started <time>` and the 11 results, to match with the logs below.

**A pass proves one shared bucket, not that it is *your* bucket.** That needs a **second client** and the logs:
1. Run 1: from the owner's machine (above).
2. Run 2: from **GitHub's network** — Actions → **Deployed check** → Run workflow (branch `dev`), or `gh workflow run deployed-check.yml --ref dev`. It runs the same test from a GitHub runner, against the fixed dev URL, with no secrets (`.github/workflows/deployed-check.yml`). Only after the web deploy of the current `dev` commit has finished: the workflow's first step refuses to start while CI or `migrate` on that commit is still running (a dispatched run is a check suite on the commit, which Railway's gate waits for), but it can't see the deploy itself. Each run uses 10 of Auth's shared 30 verifications / 5 min: don't run more than two runs within 5 minutes, or `/auth/confirm` is blocked for every dev user for a few minutes. No hotspot needed: 2026-11-13, hotspot runs came out on the home IP or on a carrier's shared IP and were hard to read.
3. **No deploy or restart of `web` between the two runs:** tags compare only within one process. `railway deployment list --service web --environment dev` shows the same active deployment before and after.
4. **The logs, per run**: start run 2 at least **3 minutes after** run 1 started, so the two windows don't overlap. Fill in both `run started` times (run 1 from your terminal, run 2 from the Actions log). The snippet prints counts and tags only, never an IP:
   ```powershell
   $runs = [ordered]@{ 'run 1' = [datetime]'<run 1 started, e.g. 2026-11-13T12:00:00Z>'; 'run 2' = [datetime]'<run 2 started>' }
   $posts = @(railway logs --service web --environment dev --http --method POST --path /auth/confirm --since 2h --json | ForEach-Object { try { $_ | ConvertFrom-Json } catch {} })
   $events = @(railway logs --service web --environment dev --since 2h --json | ForEach-Object { try { $_ | ConvertFrom-Json } catch {} } | Where-Object { $_.event -like 'rate_limit.*' })
   foreach ($name in $runs.Keys) {
     $from = $runs[$name]; $to = $from.AddMinutes(3)
     $inRun = { param($t) ([datetime]$t) -ge $from -and ([datetime]$t) -lt $to }
     $p = @($posts | Where-Object { & $inRun $_.timestamp })
     $tags = @($events | Where-Object { $_.event -eq 'rate_limit.refused' -and (& $inRun $_.timestamp) } | ForEach-Object key_tag | Sort-Object -Unique)
     $unknown = @($events | Where-Object { $_.event -eq 'rate_limit.ip_unknown' -and (& $inRun $_.timestamp) }).Count
     "${name}: POSTs $($p.Count), source IPs $(@($p | ForEach-Object srcIp | Sort-Object -Unique).Count), ip_unknown $unknown, refused tags [$($tags -join ', ')]"
   }
   "source IPs across both runs: $(@($posts | Where-Object { $t = [datetime]$_.timestamp; $runs.Values | Where-Object { $t -ge $_ -and $t -lt $_.AddMinutes(3) } } | ForEach-Object srcIp | Sort-Object -Unique).Count)"
   ```

**Pass:** both runs pass, and for **each** run: 11 POSTs, 1 source IP, 0 `ip_unknown`, exactly **one** refused tag; the two runs' tags are **different**, and there are 2 source IPs across both runs. Timing between the runs doesn't matter beyond the 3 minutes: the tags, not the 5-minute window, show whether two clients got two buckets. **Fail:** two source IPs but the same tag in both runs, or any `ip_unknown` → the app isn't keying on the real client IP: A13 open, stop. One source IP across both runs → not two networks; repeat run 2.

`rate_limit.refused` lines carry the action, the limit (`ip`, `ip_wide`, `account`, `address`), the address family and, for IP limits only, `key_tag`: a 12-hex salted HMAC of the bucket key (per process: tags compare only within one deployment's lifetime; never the IP). At most 60 lines a minute; `dropped` counts the rest.
- Checked to work both ways against a local production server (2026-11-12/13): forged IPs trusted → fails; one fixed IP → passes.
- Afterwards your IP is limited on `/auth/confirm` for 5 minutes.

## 8. M1 deploy (the `m1/engine → dev` merge and PR 16b)
The owner does every step, in this order. Nothing secret goes into chat; read-backs show names, lengths or public values only. Plan and reasons: `docs/plans/m1-pr16a.md`. **Unverified** marks behaviour nobody has observed yet: record what you see in `docs/progress.md`.

**What the merge itself does.** Its push to `dev` runs `migrate` with apply (the merge is the migration approval), then Railway deploys api, worker and web once the Actions runs pass. The new api refuses to start without `SUPABASE_PUBLISHABLE_KEY` and `EXTRACTION_DAILY_LIMIT_PER_ORG`; a refused start leaves the previous deployment serving (health check). The new worker refuses a shell parent (exit 3, no health check, so it would replace the old one and loop). With `EXTRACTION_ENABLED` unset or `false` it logs `worker.process`, then `worker.disabled`, and creates no database connection, so the leftover `DATABASE_URL` reference to the api's URL is never used.

### 8.1 Before the merge
0. **Repo** (GitHub): PR 16a, `fix/baseline-exact` and the sync `dev → m1/engine` (a merge commit) are merged; whole-diff `sec` + `qa` done; the final PR `m1/engine → dev` fully green, `evals` included.
1. **Supabase awake:** `po-agent-dev` home shows active, not "Paused" (a paused project fails `migrate`, and then nothing deploys).
2. **`migrate` dry run:** Actions → migrate → Run workflow, branch `dev`, **apply unticked**. Green, `Pending migrations: 0`, `Target: dev (ynscpsuhflxyklsfhdei), apply=false`. On a dry run the steps **Apply** and **Local and remote histories match** show as skipped: both are `if: env.APPLY == 'true'` in `migrate.yml`, so only Plan and Advisors run. That is expected.
   - **No bucket already exists** (the dry run doesn't run the migrations' `insert into storage.buckets`, which fail on purpose if the bucket exists, and would leave `migrate` half applied): Supabase → SQL Editor on `po-agent-dev`, read-only:
     ```sql
     select id from storage.buckets where id in ('documents','parses');
     ```
     Must return **0 rows**. Any row → don't merge; a bucket made by hand (the old `.env.example` default was `STORAGE_BUCKET=documents`) is dealt with first.
3. **What the merge applies:** `git fetch origin; git diff --name-only origin/dev...origin/m1/engine -- supabase/migrations`. Only new files; equal to the PR body's list.
4. **No PR environments** (§1.5): Project Settings → Environments shows **Enable PR Environments** (so it is off, and the Bot toggle is hidden); only `dev` exists in the environment list. If one is on or a PR environment exists: turn the toggles off, don't delete the environment yet, don't merge; read which of its services ran first.
5. **CLI ready:** `railway --version` (≥ 5.42.1), `railway whoami`, `cd C:\dev\po-agent\.railway; pnpm install --frozen-lockfile`; the `$env:_` note of §5.
6. **api `SUPABASE_PUBLISHABLE_KEY`:** Railway → `dev` → api → Variables → New variable; value = Supabase → Project Settings → API Keys → Publishable key (`sb_publishable_…`, the same as web's `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`). **Never** the `sb_secret_` key (the api refuses it on dev). Copy it from the "Publishable and secret API keys" tab, not "Legacy API keys" (`eyJ…`, refused by the api's pattern `^sb_publishable_[A-Za-z0-9_-]+$`); no space or newline around it. Saving stages the change; it doesn't deploy. Verify **after step 8** (whether `railway variables` shows staged values is unverified), read-only, prints booleans and lengths only:
   ```powershell
   $api = railway variables --service api --environment dev --json | ConvertFrom-Json
   $web = railway variables --service web --environment dev --json | ConvertFrom-Json
   $a = $api.SUPABASE_PUBLISHABLE_KEY; $w = $web.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY
   "prefix=$($a -clike 'sb_publishable_*')  match=$($a -ceq $w)  len api=$($a.Length) web=$($w.Length)"
   ```
   Pass: `prefix=True  match=True` and equal lengths (2026-12-25: 46 and 46).
7. **api `EXTRACTION_DAILY_LIMIT_PER_ORG`** = `200` (the IaC literal, so the later apply changes nothing).
8. **Deploy that change on the old code:** the staged-changes banner → Deploy. Old code ignores both variables. Whether staged, undeployed variables would reach the merge's autodeploy is unverified; deploying now removes the doubt. Before clicking: note each service's ACTIVE deployment (the rollback point), and in the banner's Details check that exactly the two api variables are listed (no other service, no removal, no setting or source change). Verify: SUCCESS, `/health` → `{"status":"ok"}`, `/docs` → 404; worker and web get no deployment.
   - **Watch paths:** a service's ACTIVE deployment can be older than `dev`'s head. Commits that touch none of its watch paths show as SKIPPED ("No changes to watched files"). On 2026-12-25 api was ACTIVE on #13 (#14, #15, #23 and #37 skipped); the Deploy of the staged variables deployed `dev`'s head for api (#37, `7f7469e`), not #13. Judge "old code" by the commit being `dev`'s and not `m1/engine`'s, not by it being the newest.
9. **No `railway config apply` from now until after the merge:** `dev`'s current `railway.ts` doesn't declare those two variables, so an apply would delete them.
10. **Read back names** (names and lengths only). `railway variables --json` returns one flat object `{NAME: value}` (verified 2026-12-25, CLI 5.71.0). Never print `$v` itself: it holds the values.
    ```powershell
    foreach ($svc in 'api','worker') {
      $v = railway variables --service $svc --environment dev --json | ConvertFrom-Json
      "== $svc"
      $v.PSObject.Properties | Sort-Object Name | ForEach-Object { "{0}  len={1}" -f $_.Name, ([string]$_.Value).Length }
      $hits = @($v.PSObject.Properties | Where-Object {
        $_.Name -eq 'SUPABASE_SECRET_KEY' -or $_.Name -like '*JWT_SECRET*' -or ([string]$_.Value) -like '*sb_secret_*'
      }).Count
      "secret-like: $hits"
      if ($svc -eq 'worker') { "EXTRACTION_ENABLED=[$($v.EXTRACTION_ENABLED)]" }
    }
    ```
    Also `secret-like: 0` for both. The CLI shows resolved values, so check in the dashboard that the worker's `DATABASE_URL` is still a reference to the api's.
    api: `APP_ENV`, `LOG_LEVEL`, `DATABASE_URL`, `DATABASE_CA_CERT`, `SUPABASE_URL`, `WEB_ORIGIN`, `SUPABASE_PUBLISHABLE_KEY`, `EXTRACTION_DAILY_LIMIT_PER_ORG` (plus `RAILWAY_*`), and no `SUPABASE_SECRET_KEY` or `*JWT_SECRET`. worker (same command with `--service worker`): `APP_ENV`, `LOG_LEVEL`, `DATABASE_URL` (still the reference), `DATABASE_CA_CERT`, `SUPABASE_URL`, `WEB_ORIGIN`, and no `EXTRACTION_ENABLED` (or `false`).
11. **The worker is exec'ed** (pre-check for the restart loop): Railway → `dev` → worker → **Console** tab, run only `cat /proc/1/comm`. Must print `python` (2026-12-25: `python`). `railway ssh --service worker --environment dev` does the same but needs an SSH key on your Railway account: without one it stops with "No SSH keys found" (seen 2026-12-25; no key was created). **Never** run `env`, `printenv`, `set` or read an `environ` file in either shell: it carries the service's variables. `sh`/`bash`/`dash` → don't merge; a start-command fix comes first. If neither shell is available, note it and rely on §8.2 step 1.
12. **`private` not exposed:** Supabase → Project Settings → Data API → exposed schemas are `public` (and `graphql_public`) only.
    - **No S3 access keys:** Supabase → Storage → S3 (connection settings) on `po-agent-dev` lists **no access keys**. An S3 key bypasses storage RLS on `documents` and `parses` (Follow-up M1-S3-PROTOCOL). A key exists → revoke it (or note why it must stay) before the merge.
13. **Accounts for 16b:** two **test users**, each the only owner of one org, neither in the other's org (`hosted_storage_check` needs two different users; `deployed_smoke` needs a fresh org):
    - **user B** → org **"Smoke B"** (`smoke-b`): the uploader.
    - **user A** → org **"Smoke A"** (`smoke-a`): the outsider and the smoke account. Your own account can't do this if it already has an org: `/onboarding` sends existing members to `/app` (`apps/web/src/app/onboarding/page.tsx`), and the web has no other way to create a second org.
    - Create each: Supabase → Authentication → Users → Invite user (`invite-pilot-user.md`), set the password, then onboarding (name + short name). Open each link in a private window and finish one user before the next. Don't use `tools.add_member` for either. On 2026-12-25 Invite failed with "Error sending invite email" (Follow-up M1-SMTP-INVITE), so both were made with **Add user → Create new user**, Auto Confirm on; that is for test users only.
    - **Org ids:** `/app` on the old code shows no ids. SQL Editor, read-only:
      ```sql
      select o.name, o.slug, o.id, count(m.user_id) as members from public.organizations o left join public.memberships m on m.org_id = o.id where o.name in ('Smoke A', 'Smoke B') group by o.name, o.slug, o.id order by o.name;
      ```
      Exactly 2 rows, `members = 1` each. No uploads in either org before §8.2 allows them.
14. **Merge** (owner only) with **Create a merge commit**: it keeps the `m1/engine` commits that `progress.md` and the plans cite by hash reachable from `dev` after the branch is deleted (a squash or rebase would orphan them). Before clicking, note the ACTIVE deployment of api, worker and web (rollback points) and have Actions and the three Deployments pages open. Then straight to §8.2.

Not before the merge: the `po_worker` password (the role exists only after `migrate`), the worker's `DATABASE_URL`, `SUPABASE_SECRET_KEY`, `LLM_API_KEY` (create the dedicated dev-workspace key ahead and check its monthly spend limit), `EXTRACTION_ENABLED=true`.

### 8.2 Right after the merge (PR 16b), in order
**No upload through the web or the API until step 7 passes** (other than the one `hosted_storage_check` makes as part of step 7). The merge makes uploads possible at once (nothing like `EXTRACTION_ENABLED` gates them), but the upload rules rest on hosted facts that step 7 checks first: the signed-upload lifetime of 7200 s, the `storage.operation` value the read-back policy uses, and no extra storage policies.

1. **Watch the merge commit:** `migrate` green (apply, histories match, advisors no error). api, worker and web deployments WAITING during CI and `migrate`, then SUCCESS; record whether they waited for `migrate` (unverified so far: on the M1 merge `0b4077b`, `migrate` finished at 19:49:04Z, before `ci-ok` at 19:52:16Z, so that run couldn't show it; Follow-up M1-GATE-MIGRATE). api `/health` ok, `/docs` 404, no `startup.refused` in its log; web `/healthz` ok. **Worker log: `worker.process` with a non-shell parent, then `worker.disabled`, no restarts, no `worker.not_exec`.** A loop → emergency stop for the worker (§6) and a start-command fix PR into `dev` before anything else. Extraction is off, so no document is affected.
2. **`po_worker` password:** `supabase-project.md` §4b.1.
3. **Apply the IaC:** `git switch dev; git pull`, then from `.railway`: `config plan` → read every line. Expected: the worker gains `EXTRACTION_DAILY_COST_LIMIT_USD`, `LLM_EFFORT`, `LLM_MAX_OUTPUT_TOKENS` (and the models / provider / `EXTRACTION_ENABLED="false"` lines if PR 11's never were applied); `preserve()` lines for the worker's `SUPABASE_SECRET_KEY` and `LLM_API_KEY` that keep or show no value (what a `preserve()` on a missing variable shows is unverified: stop on anything that would set or remove a value); the api's two variables unchanged; the known display-only diff (§6); **nothing removed**. Approve → `config apply`.
   - **Seen 2026-12-26:** plan `0 to add, 13 to change, 0 to destroy` (the 7 worker literals + the 6 display-only lines); apply reported `Changes 10`. `preserve()` on a variable that doesn't exist yet created nothing (`SUPABASE_SECRET_KEY` and `LLM_API_KEY` stayed absent). Apply redeployed **all three services** (api, worker and web, each on `dev`'s head), not only the worker. Expect a deployment on every service and check each one reaches SUCCESS (api: `/health`, no `startup.refused`; web: `/healthz`).
   - Snapshot the variable **names** of api, worker and web before the plan and compare after apply (`Compare-Object`): no name may disappear.
4. **Right after apply:** worker `DATABASE_URL` = the `po_worker` session-pooler string (§4a). The worker redeploys and still logs `worker.process` + `worker.disabled`.
   - With extraction off the worker never opens a connection (no engine; Settings only check the URL's query string), so its log **doesn't prove the URL works**. Run step 6 (`check_api_role --role po_worker`) **before** this step, on the saved string; then compare Railway's value with the saved one (lengths and a `-ceq` match from a hidden `Read-Host -AsSecureString`, printed as booleans only). Roll back by setting the variable back to `${{api.DATABASE_URL}}` and deploying, not by redeploying an older deployment.
5. **Worker secrets:** `SUPABASE_SECRET_KEY` (`sb_secret_…` of `po-agent-dev`; dev only) and `LLM_API_KEY` (the dedicated key). Read back names and lengths only (step 10 of §8.1). Never on api or web.
6. **`check_api_role --role po_worker`:** all PASS (`supabase-project.md` §4b.3).
7. **Hosted checks, extraction still off:** `supabase-project.md` §4c steps 1–3 (bucket rows and policies, `private` not exposed, `hosted_storage_check` in "Smoke B", or in a fresh org on a re-run: "Smoke C" with user C in 16b). If the signed-upload lifetime isn't 7200 s, stop: the upload rules (45-minute / 3-hour windows, ADR 0018) are revisited **before** the smoke. A `NOT PROVEN` fails the step like a `FAIL`; a `CACHED` doesn't, but is recorded (ADR 0013 residual risk). Then read the Storage logs as §4c step 3 says (`appVersion`, what follows the info). Smart CDN is on because the org is on Pro: after a plan change, run this step again.
8. **Eval condition:** in the dashboard, worker `LLM_EXTRACTION_MODEL` / `LLM_MAPPING_MODEL` equal `apps/api/evals/baseline.json`, `LLM_EFFORT` / `LLM_MAX_OUTPUT_TOKENS` equal `apps/api/evals/run.json` (tests pin the file; this checks what was applied).
9. **Turn extraction on:** a 16b PR sets `EXTRACTION_ENABLED: "true"` in `railway.ts` → CI green → owner merges → `config plan` from `dev` (one line: that variable) → approve → apply. Worker log: `worker.started`, and no `worker.config_missing`, `worker.wrong_db_user` or `worker.live_llm_refused`. **Then wait until the storage check's document (of the run that passed: "Smoke C" in 16b) is `extracted` or `failed`** (`/app` as its uploader, user C in 16b; one live call), so it doesn't sit in the queue during the smoke.
10. **Deployed smoke** (acceptance criterion 1), in "Smoke A", from `apps/api`:
    ```powershell
    uv run python -m tools.deployed_smoke --api-url https://<api-domain> --supabase-url https://ynscpsuhflxyklsfhdei.supabase.co --publishable-key <sb_publishable_…> --email <user A email> --org <Smoke A org id> --confirm-host <api-domain> --confirm-host ynscpsuhflxyklsfhdei.supabase.co
    ```
    It asks for user A's password (hidden), prints the plan (six files, about 6–8 live calls, ≤ $0.50) and asks `y/N`. Pass: six lines, each final within 120 s with `schema: valid` (or `failed` with a known code, printed as WARN), exit 0. A duplicate means the org isn't fresh: use a new org. A document that stays at "Being read" (timeout) → read the worker log for `worker.config_error` (`llm_auth`, `llm_config`, `storage_auth`): a configuration error requeues the job without an error on the document, so the web shows no reason (M3-CONFIG-PAUSED). Then **one upload by hand** through the deployed web (the browser path of ADR 0018, which the script can't see): it must reach `extracted` or a known `failed`, not a 403.
11. **After the smoke:** `supabase-project.md` §4c step 4 (the `parses` checks, on the storage check's document of the run that passed, "Smoke C" in 16b), then the parse-sandbox check (M1-PARSE-NET). `railway ssh` needs an SSH key on your Railway account (§8.1 step 11); without one, decide first between adding a key and the worker's Console tab (the one-line form below the block; 16b used it):
    ```bash
    railway ssh --service worker --environment dev
    # inside: paste the whole block, nothing else (no env, printenv or set)
    python -I - <<'EOF'
    import os,pwd,resource
    def rd():
        try:
            with open('/proc/1/environ','rb') as f: f.read(1)
            return True
        except OSError: return False
    pp=[l.split()[1] for l in open('/proc/1/status') if l.startswith('PPid:')][0]
    print('pid1_comm='+open('/proc/1/comm').read().strip(),'pid1_ppid='+pp,'my_uid='+str(os.getuid()))
    r,w=os.pipe(); k=os.fork()
    if k==0:
        os.close(r); a=pwd.getpwnam('app')
        if os.getuid()==0: os.setgroups([]); os.setgid(a.pw_gid); os.setuid(a.pw_uid)
        resource.setrlimit(resource.RLIMIT_NPROC,(0,0))
        try:
            g=os.fork()
            if g==0: os._exit(0)
            os.waitpid(g,0); f='False'
        except OSError: f='True'
        os.write(w,('child_uid=%d child_reads_worker_environ=%s child_fork_refused=%s'%(os.getuid(),rd(),f)).encode()); os._exit(0)
    os.close(w); os.waitpid(k,0); print(os.read(r,4096).decode())
    EOF
    exit
    ```
    It prints only names, ids and booleans (it reads one byte of PID 1's `environ` to test access and never prints it). Pass: `pid1_comm=python pid1_ppid=0`, `child_reads_worker_environ=False`, `child_fork_refused=True`. Validated in the `po-agent-api:ci` image (PR 16a T1): the control run, without the worker's non-dumpable call, read the environ, so the check is not vacuous.

    **In the worker's Console tab** (no SSH key; 16b, 2027-01-01): the Console wraps a paste in bracketed-paste markers (`^[[200~` … `~`), so the block above, or a line pasted as is, fails with `command not found` and nothing runs. Paste one line instead: the block's Python body as base64, with `; ` before it and ` #` after it (the leading marker becomes its own failing command, the trailing one a comment). Console only: in a normal shell the leading `;` is a syntax error. This PowerShell line builds it from the block above and copies it (LF only, no trailing newline; press Enter after pasting):
    ```powershell
    $l = Get-Content -Encoding UTF8 C:\dev\po-agent\docs\runbooks\railway.md; $s = [Array]::IndexOf($l, '    python -I - <<''EOF'''); $e = [Array]::IndexOf($l, '    EOF'); $py = ($l[($s+1)..($e-1)] | ForEach-Object { $_.Substring(4) }) -join "`n"; "; echo $([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($py + "`n"))) | base64 -d | python -I - #" | Set-Clipboard
    ```
    The same two lines must appear (the Console runs as root, so `my_uid=0`; the child still drops to `app`). The decoded bytes are the block's body: in 16b their SHA-256 was checked against it, and both forms printed the same lines in `po-agent-api:ci`, with and without the non-dumpable call.
12. **Evidence** in `docs/progress.md` (deployment ids, WAITING for `migrate` or not, the check lines, the smoke's six lines, the sandbox line); close M1-DEPLOY-VARS, M1-STORAGE-DRIFT, M1-PARSES-HOSTED, the M1-PARSE-NET smoke part and R9: **M1 closed**.

## Notes
- **The web service must stay at one replica** while the auth rate limits are in memory (ADR 0009). Before raising `replicas` for `web`, move the limiter to a shared store.
- **Every variable must be declared in `.railway/railway.ts`** (`preserve()` for secrets): `railway config apply` removes variables that exist only in the dashboard. Adding a secret = add `NAME: preserve()` in a PR, apply, then set the value in the dashboard.
- Railway project membership: owner only, at least until A18 is checked.
- Migrations are not run by Railway; `migrate.yml` owns them (expand/contract, ADR 0008).
- Rollback: Railway → service → Deployments → the last good one → Redeploy (never `railway up` once §6 is on). Schema changes are not rolled back by this.
- `.railway/railway.ts` refuses any environment except `dev` until P1. IaC tests: `cd .railway; pnpm test` (`node --test`, CI step "Railway IaC tests" in the `images` job).
- The worker must stay at **one replica** (ADR 0013, tested in `.railway/railway.test.ts`).
- Local integration tests (A6): GoTrue allows 30 sign-ins / 5 min / IP, so repeated runs can fail with 429 — wait 5 minutes. After laptop sleep, Docker's clock can drift > 30 s and tokens look expired: `supabase stop; supabase start`.
