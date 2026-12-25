## What & why

## How to test

## Checklist
- [ ] Tests added/updated and passing locally
- [ ] Migration added (if schema changed) with RLS + isolation test
- [ ] `sec` subagent reviewed (auth / RLS / uploads / webhooks / prompts)
- [ ] docs/progress.md updated
- [ ] No secrets, PII, or real customer documents in the diff
- [ ] Prompt or model change: link to the evals-live run and the baseline diff (N/A otherwise)
- [ ] `evals/baseline.json` changed: written by `--replay --write-baseline`, never by hand; `evals` green (checklist in `apps/api/evals/README.md`; N/A otherwise)
