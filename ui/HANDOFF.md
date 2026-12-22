## Module: ui
Status: DONE

Built:
- `app/`: inbox (`/`), request detail (`/approvals/[id]`), audit log (`/audit`), metrics (`/metrics`), `/health`, and proxy route handlers under `/api/*`
- `components/`: decision form and outcome, evidence, verdict, audit table, chain status, export, bar tables
- `lib/`: gate client, proxy, session, TypeScript mirror of the gate-facing contracts with runtime checks, formatting
- `tests/`: unit tests, `stub-gate.ts` (in-memory gate that follows `docs/interfaces.md`), HTTP round trip

Tests: `npm test` → 58 passed / 0 failed (54 unit, 4 round trip)
- `npm test` runs the unit tests, then a production build, then the round trip against the built app.

Lint/types: `npm run lint` (oxlint, warnings are errors) clean; `npm run typecheck` (strict) clean; `npm run build` clean.

Acceptance criteria (PROJECT.md §6.6):
- Escalation inbox with evidence, reasons, approve and reject: met
- Audit log viewer: met (paging, chain status, JSONL and PDF export)
- Metrics page: met
- Approve/reject round-trips to the gateway in an e2e test: met at HTTP level against the stub gate. The Integrator adds the browser e2e against the real gate.

Checked by hand, not automated:
- Every page in headless Chrome with the stub gate, light and dark, plus the inbox and detail at 390 px. A decision was made by clicking the button.
- The same with the real `gate` and `erp_mock` as they were on 2026-12-23 (SQLite, `rules_only`): one payment was approved in the browser and executed. The screenshots led to small layout and label changes; those were not re-checked against the real gate.

Assumptions made:
- Session: the `X-Session-Id` header wins, then the cookie set by the switcher in the page header, then `default`.
- `docs/interfaces.md` does not fix the `/metrics` keys. The page reads the keys of `gate/service.py` and lists anything else under "Other values".
- Audit `seq` starts at 1 in each session without gaps. "Previous" and "Latest" rely on it.
- The audit "Result" column shows the decision, or the execution status for EXECUTION records. The raw `status` is in the row details.

Known issues:
- No login on the approval inbox: anyone who can open the UI can approve under any name. PROJECT.md §6.8 plans a password; add it before a public deployment.
- The CSP allows inline scripts because Next.js needs them without per-request nonces.
- Vendor text is labelled by field name (`notes`, `vendor_ref`, `remit_iban`). A reason that quotes vendor text is shown as plain text but not labelled.
- There is no Dockerfile. `ui` is not in CI yet either, because both are outside this module.

How to use:
- `npm ci && npm run build`, then `GATE_URL=http://localhost:8000 npm start`. `PORT` defaults to 3000. `GATE_URL` is read at run time.
- Docker: copy `.next/standalone` after `npm run build` (static files are already inside) and run `node server.js` with `HOSTNAME=0.0.0.0`. Building needs Node 22.18 or later.
- Without a gate: `npm run stub-gate` in one terminal, `npm run dev` in another.
