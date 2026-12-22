## Module: deploy (containers)
Status: PARTIAL. Containers, compose, CI and deployment files are done. Nothing has been deployed, and the public protections of PROJECT.md §6.8 are not built.

Built:
- `deploy/Dockerfile.python` (targets `erp_mock` and `gate`), `deploy/Dockerfile.ui`, root `.dockerignore` (allowlist)
- `docker-compose.yml`: Postgres, erp_mock, gate, ui, with health checks. Runs without `.env`. `deploy/compose.erp-port.yml` publishes the ERP on `127.0.0.1:8001`.
- `deploy/compose.prod.yml`: read-only containers without capabilities, Gemini settings, optional Neon through `PROD_DATABASE_URL`
- `deploy/railway/railway.ts`: Railway settings for all three services
- `deploy/smoke.py`: end-to-end check over MCP and HTTP, no LLM calls
- `.github/workflows/ci.yml` (new jobs `ui`, `postgres`, `images`) and `deploy.yml` (tags `v*`)
- `deploy/README.md`

Image sizes (`docker images`: disk usage / compressed content):

| Image | Disk | Compressed | On top of its base |
|---|---|---|---|
| `chillbill-erp_mock` | 424 MB | 98.6 MB | 191 MB, of which 189 MB is the virtual environment |
| `chillbill-gate` | 424 MB | 98.6 MB | the same layers, nothing extra |
| `chillbill-ui` | 266 MB | 65.6 MB | 19 MB |

- erp_mock and gate have identical layers, so together they take 424 MB. All three take about 690 MB.
- Bases, included above: `python:3.12-slim` 180 MB, `node:24-alpine` 244 MB. The `uv` image (65.5 MB) is needed only for building.
- Memory when idle: gate 125 MB, erp_mock 120 MB, Postgres 65 MB, ui 52 MB.

Tests, run on Docker Desktop with `COMPOSE_DISABLE_ENV_FILE=1` to match a fresh clone:
- `docker compose up -d --wait` → all four healthy, 14 s with images built
- `python deploy/smoke.py` with `GATE_MODE=rules_only` → 8 of 8 checks passed: health, one executed and one held write over MCP, audit chain, the held write in the UI inbox, rejection
- `psql`: audit records and approval are in Postgres. The chain still verifies after restarting gate and erp_mock.
- `pytest -m docker tests/gate tests/erp_mock` → 3 passed / 0 failed, in a temporary database that the tests create. All 3 are gate tests; erp_mock has none.
- `compose.prod.yml` → healthy, smoke test 8 of 8, on local Postgres
- From the gate container, `host.docker.internal:11434` answers with the Ollama version. No model was called.

Lint/types: ruff and mypy clean on `deploy/smoke.py`; actionlint clean on both workflows; `railway.ts` passes `tsc --strict` and evaluates to the expected three services.

Acceptance criteria:
- `docker compose up` starts erp_mock, gateway, Postgres, UI (§8): met
- CI green (§8): not known. The workflows have not run on GitHub.
- Public URL runs the demo, health checks pass (§6.8): not met, needs the human and the missing protections
- Budget cap stops LLM calls (§6.8): not met, not built
- `railway.toml` per service (§6.8): not met on purpose, see below

Assumptions made:
- `railway.ts` replaces `railway.toml`: Railway's documentation says new services cannot use `railway.toml`, and existing files stop working on 2027-01-01.
- On Railway the ERP service is called `erp-mock`, to avoid an underscore in a host name.
- Railway's documentation mentions no build target, so its builds use the last stage and choose the service by start command.
- The `agents` group is not installed, because neither service imports it.

Known issues:
- Not tested: any Railway command, `railway config plan`, Neon, TLS to the database, and Gemini.
- The UI inbox was checked in the served HTML, not in a browser.
- Of the CI commands for `ui`, I ran lint (clean) and the unit tests (97 passed), and the image build runs `npm run build`. I did not run typecheck or the round-trip test, because they write to `ui/.next` while the module is being edited.
- The images hold the modules as they were in the working tree during the build. Rebuild after the current gate and ui edits.
- Compose passes `LLM_PROVIDER`, model names and keys from `.env`, but ignores its `DATABASE_URL`, `ERP_URL` and `OLLAMA_HOST`, which point to localhost.

Changes needed from others:
- `Makefile`, `up`: add `--wait`, so that it reports an unhealthy service.
- `PROJECT.md` §6.8 and `docs/DECISIONS.md`: record `railway.ts` instead of `railway.toml`.
- `docs/interfaces.md`: say that compose does not publish erp_mock, and name the override. Evals against the compose ERP need it.
- `ui/HANDOFF.md`: "There is no Dockerfile" and "not in CI" are out of date.
- `gate`, `ui`: login, sandbox sessions, rate limits and the budget cap, before any public domain.
- When the "Run demo task" button is built: allow `agents` (and `tasks` if used) in `.dockerignore`, copy them in `Dockerfile.python`, and add `--group agents`.
- Optional: `erp_mock` tests marked `docker`. The CI job already collects that folder.

How to use:
- `docker compose up --build -d --wait`, then open http://localhost:3000. `GATE_MODE=rules_only` runs it without an LLM.
- `uv run python deploy/smoke.py` checks it. `docker compose down` stops it; `-v` also deletes its data.
- Deployment: follow `deploy/README.md`.
