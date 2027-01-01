# Runbook — set up a hosted Supabase project (dev now, prod at P1)

The same steps create `po-agent-dev` (0.5b) and later `po-agent-prod` (pilot gate P1, Pro plan, org "PO Agent"). Replace `<env>` with `dev` or `production` and `<ref>` with the project ref (20 lowercase letters, from `https://supabase.com/dashboard/project/<ref>`; it isn't secret). dev: `ynscpsuhflxyklsfhdei`.

**Secrets never go into chat, files, commits or `$env:` lines** (PowerShell 5.1 keeps typed lines in its history file). They go into the Supabase dashboard, the GitHub web UI, Railway's dashboard, or the hidden prompts of the tools below, and live in your password manager.

## 1. Create the project (dashboard)
- Organization **PO Agent**. dev: Free plan. prod: Pro plan (P1).
- Name `po-agent-<env>`, region **East US (North Virginia)** = `us-east-1` (not `us-east-2`).
- Database password: generate a strong one and save it in the password manager.
- Security options:
  - **Enable Data API: on.** The operator script (`admin_add_member` RPC) and the e2e cleanup use it.
  - **Automatically expose new tables: off.** Our migrations revoke default grants and grant explicitly, so the cloud behaves like local.
  - **Enable automatic RLS: off.** Migrations enable and force RLS on every table themselves (pgTAP checks it); `db advisors` in `migrate.yml` flags any table without RLS.
- **Right after creating it:** Authentication → Sign In / Providers → turn **off** "Allow new users to sign up". Hosted projects allow sign-up by default; the rest of the Auth settings come in step 5.
- Free projects pause after about a week without activity: restore from the dashboard before running `migrate`.

## 2. GitHub environment `<env>`
Created (0.5b, approved): `dev` deploys only from branch `dev`, `production` only from `main`. `production` has no secret until P1, so `migrate` on `main` stops with a clear error.
- **Variable** `SUPABASE_PROJECT_REF` = `<ref>`.
- **One secret**, added by the owner in the web UI (Settings → Environments → `<env>` → Environment secrets → Add environment secret):
  - `SUPABASE_DB_URL`: dashboard → **Connect** → **Session pooler** → the URI for user `postgres.<ref>`, with `[YOUR-PASSWORD]` replaced by the database password. If the password has special characters, they must be percent-encoded (`@` → `%40`, `#` → `%23`, `/` → `%2F`, `?` → `%3F`, `:` → `%3A`, `%` → `%25`).
- **No Supabase access token:** a personal token reaches every project on the account, prod included (`sec` M1). The workflow uses only the database URL of its own environment.
- Never add `SUPABASE_*` as repository-level secrets: only environment secrets, so the branch rules apply.

## 3. Apply the migrations
GitHub → Actions → **migrate** → Run workflow:
- dev: branch `dev`. First run with **apply unticked** (dry run), read the plan, then run again with **apply ticked**. Afterwards every push to `dev` that changes `supabase/migrations/**` applies automatically.
- production: branch `main` only, by hand, the same dry run first.

The workflow checks:
- the URL belongs to this environment's project and doesn't weaken TLS;
- it refuses to push roles or seeds (A2);
- local and remote migration histories match;
- `db advisors` reports no errors.

The commands live in `.github/scripts/supabase-migrate.sh` (Supabase CLI **3.8.0** since M2 PR 1; `--remote=<url>`, `--yes` on the apply only). The CI `db` job runs the same script against the local stack on every PR that touches `supabase/`, `apps/api/`, `.github/workflows/` or `.github/scripts/` (`migrate-contract.sh`): flags, JSON shapes, one transaction per migration file, TLS verify-full refusing an untrusted server, and no password in the output on success or failure (also with reserved URL characters). It also runs the CLI against the db container's bridge address, which the CLI treats as non-local: an apply without `--yes` must be refused with nothing changed, and a failing file must still leave nothing. TLS to the real hosted pooler is checked only by the dry run and 0-pending apply on `dev` after a CLI upgrade.

The CLI is the release binary for 3.8.0, checked against a sha256 in `.github/scripts/install-supabase-cli.sh` (no npm install; the same binary in `db`, `e2e-auth` and `migrate`). The script connects to the hosted database with **TLS verify-full** against the Supabase CA, whatever `sslmode` the secret carries. It needs the GitHub environment **variable `SUPABASE_DB_CA_CERT`**: the certificate text from Dashboard → Database → SSL Configuration → Download certificate (the same text as Railway's `DATABASE_CA_CERT`; public, so a variable, not a secret). Without it the workflow stops at "Environment is configured". Only `SUPABASE_TELEMETRY_DISABLED`, `SUPABASE_ENV` and `SUPABASE_INTERNAL_IMAGE_REGISTRY` may be set among `SUPABASE_*` variables; the script stops on any other (v3 reads e.g. `SUPABASE_YES` as a flag).

**No PR with migrations merges into `dev` before the owner's first two v3 runs** (dry run, then apply with 0 pending) have passed: otherwise that merge would be the first hosted v3 apply.

**Never during a Supabase maintenance window.** Don't merge a PR with migrations into `dev` (its push applies them) and don't run the workflow while Supabase has announced maintenance for the project's region. **Announced: 2027-01-05, 14:00–17:00** (owner, 2027-01-01). **The time zone is not recorded yet:** take it from Supabase's notice and write the window here in UTC; until then, keep the whole of 2027-01-05 free of migrate runs and migration merges. Nothing enforces the window: it is on whoever merges or runs. Check [status.supabase.com](https://status.supabase.com) before a run.

**How a failed apply behaves** (checked in the CLI 3.8.0 source, `apps/cli/src/command-internal/migration-apply.ts`, and by the contract test): each migration file is sent as one batch with a single Sync, i.e. one transaction, and its history row is in the same batch. A file that fails leaves nothing of itself and no history row; files before it in the same run **stay applied** (each file commits on its own). `apps/api/tests/test_migrations_transactional.py` refuses the statements that would break this (`… CONCURRENTLY`, `VACUUM`, `ALTER SYSTEM`, `CLUSTER`, top-level `BEGIN`/`COMMIT`, the `pg-delta: transaction=false` header, and `CREATE/DROP DATABASE|TABLESPACE`, `… SUBSCRIPTION`, `REINDEX SYSTEM|DATABASE`, which commit at once when first in the batch).

**Rolling back a CLI upgrade** (e.g. 3.8.0 breaks `migrate` after the merge):
1. Nothing to undo in the database if the failure is in a dry run, or in an apply with 0 pending (a no-op). A failed apply of a real migration leaves the failing file unapplied (above); earlier files of that run are applied and recorded, and the code that needs them may already be deploying (M1-GATE-MIGRATE).
2. A PR with `git revert <the upgrade's merge commit>` into `dev` puts back the old pins (CLI 2.117.0 via `setup-cli` v1.7.3, `checkout`) and the old script form; the owner merges. It changes only `.github/`, docs and tests, so no service redeploys. The `SUPABASE_DB_CA_CERT` variable can stay (the old workflow ignores it).
3. Then Actions → migrate → Run workflow on `dev`: dry run first, then apply, with the old CLI.
4. Never `supabase migration repair` without a reviewed plan: the history decides what the next run applies.

Never run `supabase db push --include-roles` against a hosted project: it would push the local `po_api` password from `supabase/roles.sql`.

## 4. The API role `po_api` (A2)
Migrations create `po_api` **without a password**, so it can't log in until you set one.
1. **Don't type the password in the SQL editor**: Supabase saves editor queries as snippets, and logs may record the statement (`sec` M2).
2. From `apps/api`, let the tool generate it:
   ```powershell
   uv run python -m tools.set_api_role_password --generate --ca-file <path to prod-ca-2021.crt>
   ```
   - It asks (hidden) only for the `postgres` session-pooler connection string, the same one as `SUPABASE_DB_URL`. Supabase → Connect → Session pooler shows it with the placeholder `[YOUR-DATABASE-PASSWORD]` (brackets included): replace the whole placeholder with the database password before pasting.
   - After the paste it prints just `received N chars, starts with postgresql://: yes`, never the content. If it says `no`, or the length looks wrong, the paste didn't arrive whole; nothing has been sent yet.
   - It generates a 40-character password (letters and digits, so nothing needs encoding). It computes the SCRAM-SHA-256 verifier on your machine and sends only that.
   - It prints the password and the ready `po_api` connection string **once**, at the end. Save both in the password manager, then clear the screen and scrollback with `cls`.
   - Without `--generate` it asks for a password twice (24–72 printable ASCII characters, no spaces) and confirms only the length of each input.
3. The API's `DATABASE_URL` (Railway only, 0.5c) is the **session pooler** URL for user `po_api.<ref>` with that password: Supavisor session mode, port 5432, works over IPv4. The direct connection is IPv6-only.
4. Check it:
   ```powershell
   uv run python -m tools.check_api_role --ca-file <path to prod-ca-2021.crt>
   ```
   The CA certificate comes from Dashboard → Database → SSL Configuration → Download certificate. Without `--ca-file` the tool still encrypts, but doesn't verify the certificate.

   Every line must be PASS:
   - login (over TLS), PG ≥ 16;
   - login only, with no extra powers;
   - member of `authenticated` only (SET, not INHERIT);
   - no access of its own;
   - the switch to `authenticated` with RLS;
   - the 8 s / 15 s timeouts;
   - the local password `po_api_local_only` is **rejected** (an auth error, not a network error).

   "TEMP privilege" is informational (A4).
5. The rejection check makes one deliberate failed login. Running it many times in a row can get your IP banned by Supabase: Dashboard → Database → Network bans (or `supabase network-bans`) to lift it.

## 4b. The worker role `po_worker` (ADR 0013; M1 PR 11)
**When:** in PR 16b, after the final `m1/engine → dev` merge and after `migrate` applied PR 11's migrations (they create `po_worker` **without a password**). **Who:** the owner, in his own terminal; nothing of it goes into chat.
1. From `apps/api`, generate and set the password (same rules as §4: only a SCRAM verifier is sent, the password and connection string are printed once):
   ```powershell
   uv run python -m tools.set_api_role_password --role po_worker --generate --ca-file <path to prod-ca-2021.crt>
   ```
   It asks (hidden) for the `postgres` session-pooler string and prints the `po_worker.<ref>` connection string. Save both in the password manager, then `cls`.
2. That string is the worker's `DATABASE_URL` in Railway (`railway.md` §4a), set right after 16b's `config apply`. Never on `api`.
3. Check it:
   ```powershell
   uv run python -m tools.check_api_role --role po_worker --ca-file <path to prod-ca-2021.crt>
   ```
   Every line must be PASS:
   - login (over TLS), PG ≥ 16; login only, with no extra powers;
   - **member of no role**, and the switch to `authenticated` is refused;
   - `organizations`, `memberships`, `documents.original_filename` and `documents.sender_email` → permission denied;
   - the org setting is unset at login, and `jobs`, `documents`, `extractions`, `llm_calls` show 0 rows;
   - EXECUTE in `public` / `private` is exactly `private.claim_job`;
   - the whole surface, hosted PUBLIC defaults included: USAGE on exactly `private` and `public`, no other function in any schema it can use, no privilege on any other table or view, no CREATE on the database or any schema. A FAIL names the objects: stop and have them reviewed, don't widen the tool's list;
   - the 8 s / 15 s timeouts;
   - the local password `po_worker_local_only` is **rejected**.

   "TEMP privilege" is informational. The same IP-ban note as §4 item 5 applies.
4. **Never run `private.claim_job` by hand** on a hosted project (the tool doesn't either): it sweeps and claims real jobs.

## 4c. M1 hosted checks (PR 16b; tools from M1 PR 16a)
**When:** 16b, in the order of `railway.md` §8.2 (steps 1–3 at §8.2 step 7, with extraction off; step 4 at §8.2 step 11, after the smoke). **Who:** the owner, in their own terminal. Emails passed as arguments stay in PowerShell's history file (`(Get-PSReadLineOption).HistorySavePath`); no secret is ever an argument. The tools are owner-only (agents are denied them); they never print a password, token or connection string, and refuse any hosted project except dev (`ynscpsuhflxyklsfhdei`).

1. **Bucket rows** (SQL editor, read-only; a SELECT changes nothing):
   ```sql
   select id, public, file_size_limit, allowed_mime_types from storage.buckets order by id;
   select policyname, cmd, roles from pg_policies where schemaname = 'storage' and tablename = 'objects' order by policyname;
   ```
   Expected: `documents` private, 20971520, the six upload types (pdf, png, jpeg, message/rfc822, xlsx, text/csv); `parses` private, 20971520, `{application/json}`. Policies: exactly `documents_insert_own_pending` (INSERT) and `documents_select_own_pending` (SELECT), both for `authenticated`; **no policy mentions `parses`** (only the worker's secret key reaches it).

   **Member columns on `documents`** (ADR 0014; migration `20261220132104`): in the same editor, read-only:
   ```sql
   select has_table_privilege('authenticated', 'public.documents', 'SELECT') as table_grant,
          has_column_privilege('authenticated', 'public.documents', 'sha256', 'SELECT') as sha256,
          has_column_privilege('authenticated', 'public.documents', 'storage_path', 'SELECT') as storage_path,
          has_column_privilege('authenticated', 'public.documents', 'sender_email', 'SELECT') as sender_email,
          has_column_privilege('authenticated', 'public.documents', 'status', 'SELECT') as status;
   ```
   Expected: `false, false, false, false, true`. If any of the first four is `true`, a grant that `migrate` didn't revoke exists (for example one made in the dashboard): stop and fix it with a new migration before the smoke.
2. **`private` is not exposed:** Project Settings → Data API → exposed schemas: `public` (and `graphql_public`), never `private`.
3. **`hosted_storage_check`** (R9, M1-STORAGE-DRIFT, signed-upload lifetime). Needs: user B (uploader) in org "Smoke B", user A (outsider; a test user, `railway.md` §8.1 step 13) in "Smoke A" only, the CA certificate, the `po_api` session-pooler string from your password manager. From `apps/api`:
   ```powershell
   uv run python -m tools.hosted_storage_check --api-url https://<api-domain> --supabase-url https://ynscpsuhflxyklsfhdei.supabase.co --publishable-key <sb_publishable_…> --uploader-email <user B email> --uploader-org <Smoke B org id> --outsider-email <user A email> --outsider-org <Smoke A org id> --confirm-host <api-domain> --confirm-host ynscpsuhflxyklsfhdei.supabase.co --confirm-host <pooler host> --ca-file <path to prod-ca-2021.crt>
   ```
   - It asks (hidden) for the `po_api` string, then both passwords; after each paste it prints only the length and whether it looks right.
   - One database call, as the deployed API makes it: `register_document` as `authenticated` with user B's own claims (a pending document). Then storage and API calls only.
   - Pass: every line `PASS` (or `CACHED`, below), exit 0. The lines cover: lifetime `exp - iat = 7200 s`; upload through the signed URL; the own pending **info** (the request Smart CDN sends storage-api first, ADR 0013 "16b fix") and the own pending **read-back** (with a cache nonce, as the API sends it) and one plain read, on separate lines; own pending object can't be signed; cross-org writes refused both ways; the outsider can't read, info, sign, list or open a public URL; the API's resume confirms the upload (`received`, not 409 `upload_incomplete`); after that no member reads the object; the API answers 404 across orgs.
   - `NOT PROVEN`: a refusal whose control failed. Either the own pending info/read-back failed, so every refusal could also be "nothing works", or the resume didn't confirm, so the "confirmed object" lines prove nothing. It fails the run like a `FAIL`: fix the failing control, then re-run in a fresh org.
   - `CACHED`: only on the uploader's plain read or plain info of its **confirmed** object, and only with the CDN's own proof (`cf-cache-status` HIT or STALE). The tool makes one plain read while the object is pending on purpose, because that is the scenario. It is ADR 0013's residual risk: the uploader's own bytes, served from cache. It doesn't fail the run, but record it.
     - The same read and info with a nonce must still be `PASS` (refused).
     - A 200 without that proof is a `FAIL`, and so is any 200 for the outsider.
     - `CACHED` on the **new session** line (a second sign-in of the uploader, used only after the confirm) means the cache outlives the JWT. Record it for the owner (ADR 0013).
     - The tool signs the uploader in twice at the start. Both use the one password prompt, which isn't kept.
   - **Storage logs after the run** (Logs → Storage, the run's minute; record only route, operation, status and `appVersion`, never request ids, IPs or user ids): note `appVersion`, and for the own pending read-back whether a `GET /object/authenticated/...` (operation `storage.object.get_authenticated`) followed the `GET /object/info/authenticated/...` (operation `object.get_authenticated_info`, 200), or only the info (bytes from the CDN cache). If `appVersion` isn't `supabase/storage-api-version`, move the pin in a PR (ADR 0013).
   - **Smart CDN depends on the plan** (Pro and above). After a plan change, or Smart CDN turned on or off, run this step again.
   - The document it makes stays in the uploader's org, queued. It is extracted (one live call) once extraction is on; `railway.md` §8.2 step 9 waits for it. A second run in the same org stops with "already has the check's file": that's expected, the check needs a fresh pending document: use a fresh org with its own uploader (16b, 2026-12-30: user C in "Smoke C"). Later steps (`railway.md` §8.2 steps 9 and 11, step 4 below) use the document of the run that passed.
   - A `FAIL` on the lifetime: stop before the smoke (the upload windows of ADR 0018 assume 2 h). Any other `FAIL`: stop and have it reviewed before extraction is turned on.
4. **`parses` refusals** (M1-PARSES-HOSTED, after extraction is on): use the document of the step 3 run that passed ("Smoke C" in 16b) (its id is on the `pending document registered` line; `railway.md` §8.2 step 9 waits until it is processed). The uploader in the command must be the member of that document's org, so it is the same command. First check that its parse record exists (SQL editor, read-only), otherwise every refusal would pass on a missing object:
   ```sql
   select count(*) from storage.objects where bucket_id = 'parses' and name = '<uploader org id>/<document id>/parse.v1.json';
   ```
   It must be `1`. (`0` with a `failed` document means the file was refused before parsing: pick another processed document of that org, e.g. upload one PDF there through the web.) Then run the step 3 command with `--parses-document <document id>` added and without `--confirm-host <pooler host>` / `--ca-file` (no database step, no `po_api` prompt; both passwords are asked). Pass: every line `PASS` (read, sign, list, public URL refused for both members; a member's write refused by policy, not by the type filter).

## 5. Auth settings (A14, D6)
`supabase/config.toml` holds the Auth settings: sign-up off, confirmations on, minimum 12, `secure_password_change`, `otp_length = 8`, TOTP enabled, the invite / recovery / magic-link templates. **`supabase config push` only for a project that has a `[remotes.<env>]` block** (`sec` M4):
- `config push` sends every property the file declares, local values included, and doesn't ask when run non-interactively.
- Without the overrides it would push `site_url` / redirect URLs pointing to `localhost`, so invite and reset links would go to localhost.
- It would also push `max_frequency = "1s"` with `email_sent = 2` per hour, so a few reset requests would use up the email quota.

The `[remotes.<env>]` block (dev: `[remotes.dev]`, added in A14; prod: add `[remotes.prod]` at P1) sets only:
- `project_id = "<ref>"`;
- `auth.site_url` and `auth.additional_redirect_urls`: the exact deployed web origin only (https, no localhost, no wildcards, no trailing slash);
- `auth.email.max_frequency = "60s"`.

**The hosted email rate limit is set by hand**, not by the file: the CLI pushes `auth.rate_limit.email_sent` only when `[auth.email.smtp]` is enabled in `config.toml`, and SMTP stays in the dashboard. Dashboard → Authentication → Rate Limits → "emails sent per hour" = **30** (needs custom SMTP); check it is still there after saving.

`apps/api/tests/test_supabase_config.py` pins this: the base hardening values; no `[auth.email.smtp]`, no hooks, no other sign-in providers / phone MFA / OAuth server in the base file (all of it would be pushed); the exact dev origin; and that a remote block overrides nothing but the URLs and `max_frequency` (so signup, confirmations, password and OTP rules can't be weakened per environment).

Then, **the owner, in their own terminal** — never an agent session, never with `--yes` (a non-interactive push proceeds without asking). No `link` needed: `--project-ref` targets the project directly. If the CLI says you are not logged in, run `supabase login` first (browser).
```powershell
cd C:\dev\po-agent                     # on an up-to-date `dev` that contains the remote block
supabase config diff --project-ref ynscpsuhflxyklsfhdei --exit-code
                                       # paste the output for review before anything is pushed
```
With CLI v3 (CI uses 3.8.0 since M2 PR 1; the owner's local CLI stays 2.117.0 until they upgrade it) the same check is `supabase config diff --remote=ynscpsuhflxyklsfhdei --exit-code`, and no `SUPABASE_*` variable may be set in that terminal: v3 lets them override `config.toml` and the `[remotes.dev]` block.
The ref must be one that has a `[remotes.*]` block: for any other ref the base values (localhost, 1s) are compared (first output line: `Comparing against project … using [remotes.dev]` — if it doesn't say `[remotes.dev]`, stop).

**dev: the diff is a check, not a push (decided 2026-11-12).** `config push` works per resource (auth, pooler, storage, …) and would also offer to push local pooler and storage defaults (Enter = yes). So Auth differences are fixed **by hand in the dashboard**, and `config diff` is re-run until only the accepted differences below remain. Exit code 2 is expected because of them.

**Accepted differences on `po-agent-dev`** (13, checked 2026-11-12; `class` as printed by the JSON output):

| Path | Class | Why it stays |
|---|---|---|
| `auth.email.smtp.{enabled, host, port, user, admin_email, sender_name}` | remote_only | SMTP lives in the dashboard (Resend); the file declares none of it, so nothing compares or pushes it |
| `auth.password_requirements` | local_only | `""` locally, unset in the cloud: both mean no composition rules (D6) |
| `auth.sms.twilio.enabled` | update (local false, remote true) | Twilio is the selected SMS provider, but phone sign-in is off (`auth.sms.enable_signup` matches `false`; Phone provider off in the dashboard) |
| `db.pooler.default_pool_size` / `max_client_conn` | update (20/100 local, 15/200 remote) | Supabase sets these per compute size; the file's values are local defaults |
| `storage.vector.enabled` | update (true local, false remote) | Vector buckets aren't used; not on the Free plan |
| `storage.vector.max_buckets` / `max_indexes` | local_only | Same |

**Stop and ask on anything else**, in particular:
- any `auth.*` difference not in the table (fix it in the dashboard, then re-run the diff);
- `site_url` showing localhost;
- an `auth.email.smtp.*` line whose class is **not** `remote_only` (the file would be overwriting SMTP);
- `db.network_restrictions`, MFA factors, providers, `[api]`.

`auth.rate_limit.email_sent` is not compared (listed as unmanaged): check it in the dashboard (30/h).

`config push` stays for later (e.g. prod at P1, with matching remote overrides for pooler/storage so only Auth differs). If it is ever used: the owner only, interactively, typing `n` to every resource not approved, then the diff again.
- **SMTP is set in the dashboard, not in `config.toml`** (Authentication → Emails → SMTP settings), by the owner:
  - Until P2: Resend's test sender. Host `smtp.resend.com`, port `465`, username `resend`, password = a Resend API key (sending access only), sender `onboarding@resend.dev`, name `PO Agent (dev)`. The test sender only delivers to the Resend account's own address, which is enough to test invites and resets in dev.
  - At P2: sender on `mail.<domain>` after SPF / DKIM / DMARC are verified in Resend, in both projects.
- On new Free projects, custom email templates work only with custom SMTP (A11): without SMTP, invite links won't reach `/auth/confirm`.
- **Email templates:** pushed by `config push` from `supabase/templates/*.html` once the remote block is in use (dev after A14). Before that (and for any project without a remote block) they are pasted by hand in the dashboard (Authentication → Email Templates). Invite, Reset Password and Magic Link must match `supabase/templates/*.html` (body without the HTML comments; subjects from `config.toml`). Any change to those files = paste it again in every hosted project.
  - Symptom of the **default** templates still in place (seen in 0.5c): the email link goes through `…supabase.co/auth/v1/verify` and lands on `<site_url>/#error=access_denied&error_code=otp_expired`. The default link spends the token on GET (scanners can use it up) and redirects to the Site URL. Ours links straight to `<site_url>/auth/confirm?token_hash=…`.
- **URL Configuration** (set by `config push` from the remote block; by hand only for a project without one): Site URL = the exact web origin (`https://web-dev-3fce.up.railway.app` for dev; no trailing slash, no path). Check it is still there after saving: in 0.5c it wasn't saved the first time. The app sends no `redirectTo` (templates build the link), so Redirect URLs only needs that same origin; no wildcards.
- Dev emails from `onboarding@resend.dev` land in spam (expected); fixed by the P2 sender domain.
- **Leaked password protection (A10):** Pro feature. Record "not available" for dev and enable it at P1.
- **Password minimum (A19):** Auth counts bytes, not characters; the web enforces 12 characters.

## 6. Verify
- `migrate` run green: histories match, advisors show no errors.
- `check_api_role`: all PASS (and `--role po_worker` after 16b, §4b).
- After 0.5c: `supabase config diff` shows only the accepted differences of §5; invite yourself (dashboard → Users → Invite) → the email arrives → the link opens `/auth/confirm` on the deployed web.
- After 16b: §4c all PASS (storage check before extraction, `parses` after the smoke); results in `docs/progress.md`.

## Notes
- Never edit a migration that is already in `dev`; add a new one.
- **Local storage-api version** (ADR 0013 "16b fix"): run the same storage-api as hosted and CI, not the CLI's default. Once per clone, and after every change of `supabase/storage-api-version`, from the repo root:
  ```powershell
  New-Item -ItemType Directory -Force supabase/.temp | Out-Null; Set-Content -NoNewline -Encoding ascii supabase/.temp/storage-version (Get-Content supabase/storage-api-version -Raw).Trim()
  ```
  ```powershell
  supabase stop; supabase start; supabase db reset
  ```
  The reset is required: a database first started on another storage-api version keeps that version's indexes, and v1.112.1 then fails every upload with `42P10`. Check with `docker ps --format "{{.Image}}"`: the storage-api image tag must equal the file.
- `admin_add_member` and the audit log come with the migrations; the operator steps are in `invite-pilot-user.md`.
- Re-running a failed document (`private.admin_rerun_document`): `rerun-document.md`.
- The API's `DATABASE_URL` must use TLS (no weak `sslmode`), verified against the Supabase CA — enforced since 0.5c: outside local the API requires `DATABASE_CA_CERT` and connects verify-full (ADR 0008, `railway.md` §4).
