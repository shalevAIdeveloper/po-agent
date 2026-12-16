# Runbook — re-run a failed document (operator, M1)

`private.admin_rerun_document` (ADR 0014; M3-RERUN, M1 part) puts a **failed** document back in the queue: a new extraction job, one audit row (`actor`, `reason`). No client role can call it, `service_role` included; it runs as its owner `postgres`. The tool `apps/api/tools/rerun_document.py` (M1 PR 16a) is the only supported way.

**Who:** the owner only, in their own terminal (it needs the `postgres` connection string). Agents are denied the tool. **Where:** the dev project `po-agent-dev` (`ynscpsuhflxyklsfhdei`) or a local stack. The tool refuses any other hosted project, even with `--confirm-host`, before it connects. It parses the string once and strictly (plain ASCII, one user and one host, no option but `sslmode`) and connects with exactly the parts it checked.

## When
- A document failed for a reason that may not repeat (e.g. `llm_timeout`, `llm_unavailable`, `llm_rate_limited`), and the user asks for it to be processed again.
- **Not** for `upload_mismatch`: the stored file isn't the one that was declared, so the file must be uploaded again (M1-REUPLOAD-AFTER-MISMATCH). The database refuses it.
- **Not** for a document that isn't `failed`, or already has a queued or running job: refused too.

A re-run makes a new extraction: **a live model call** (cost) unless the code is an input refusal that fails again before the model.

## Steps
1. Find the document id (the user's `/app/documents/<id>` URL, or the support request). Don't copy the filename or any document content anywhere.
2. From `apps/api`:
   ```powershell
   uv run python -m tools.rerun_document --document <id> --actor <your email> --reason "<why, 3–500 chars>" --confirm-host <pooler host> --ca-file <path to prod-ca-2021.crt>
   ```
   - It asks (hidden) for the `postgres` session-pooler string (the same as `SUPABASE_DB_URL`; user `postgres.ynscpsuhflxyklsfhdei`), and prints only its length and whether it starts with `postgresql://`.
   - It prints `Target: <host>`, then the document's id, status, error code and org id (nothing else), warns about the live call and asks `y/N`.
   - `--actor` (1–200 chars) and `--reason` (3–500 chars) go into the audit log; control or invisible characters are refused.
3. Success: `Re-run queued: document <id>, job <id>. Audit row written.` The worker picks it up (`/app` shows `queued`, then `extracted` or `failed`).
4. `cls` afterwards (the pasted string was hidden, but the terminal still holds the command).

## Messages
| Message | Meaning |
|---|---|
| `Only the dev project (ynscpsuhflxyklsfhdei) or a local stack is allowed…` | Another project's string. Nothing was sent |
| `Not rerunnable: …` (P0422) | Not failed, `upload_mismatch`, a live job exists, or no such document |
| `Refused by the database: actor or reason out of bounds` (P0400) | Shorten or fix `--actor` / `--reason` |
| `…not deployed on this project (migrations not applied?)` | `migrate` hasn't applied M1's migrations there |
| `Permission denied: use the project's postgres connection string` | A string for `po_api` or `po_worker` was pasted |
| `must be plain ASCII` / `exactly one user and one host` / `no option except sslmode` | Not the string from the dashboard: paste it again (percent-encode special characters in the password) |
| `Could not connect (<type>)` / `Database error (<type>)` / `unexpected failure (<type>)` | Only the error type is shown, never the host's or the string's details |

Local stack (no `--confirm-host` / `--ca-file`): the `postgres` string from `supabase status`.
