## Module: ui
Status: DONE

Built:
- `app/`: inbox (`/`), request detail (`/approvals/[id]`), audit log (`/audit`), metrics (`/metrics`), `/health`, and proxy route handlers under `/api/*`
- `components/`: decision form and outcome, evidence, verdict, audit table, chain status, export, bar tables
- `lib/`: gate client, proxy, session, TypeScript mirror of the gate-facing contracts with runtime checks, formatting
- `proxy.ts`: turns malformed escapes such as `/approvals/%` into a 404, which Next.js would answer with a bare 500
- `tests/`: unit tests, `stub-gate.ts` (in-memory gate that follows `docs/interfaces.md`), HTTP round trip

Tests: `npm test` → 104 passed / 0 failed (97 unit, 7 round trip)
- `npm test` runs the unit tests, then a production build, then the round trip against the built app.

Lint/types: `npm run lint` (oxlint, warnings are errors) clean; `npm run typecheck` (strict) clean; `npm run build` clean.

Fix round 1 (Verifier issues), each with a regression test that fails without the fix:
1. Unconfirmed decision: the panel remembers it per tab, also across a reload. A later 409 then reads "already resolved, possibly by your earlier attempt" and shows the current state. If that cannot be read, the outcome is called unknown and "Check again" re-reads it. A plain 409 keeps its wording.
2. Contract mirror: every check carries its Python annotation, and the test compares field names, annotations, enum literals, `ApprovalAction` and the session constants. Defaults and limits such as `min_length` are not compared, and the comment in `lib/contracts.ts` says what is.
3. Missing records: the table has a marked row in place of each gap and at the end of a log that was cut off. The chain notice links to that row.
4. Exports: 240 s for building and streaming together. A build that takes longer gives a 504, a stream that takes longer breaks off, and the page reports a failed export.
5. Numbers in `args`, `data`, `detail` and `result` are shown with the digits that were sent (`lib/json.ts`).
6. A reviewer name needs at least one visible character, in the form and in the proxy.
7. Approve, reject and session switch compare `Origin` with `Host` or `X-Forwarded-Host` when the browser sends no `Sec-Fetch-Site`. The scheme is ignored, so it works behind a proxy that ends TLS.
8. The bare 500s are gone: 415 for a session request that is not a form (400 if unreadable), 404 for malformed IDs, and unknown verdict sources are shown as text.
9. `GateStatus.ALLOWED` is in the mirror, the audit table and the stub gate. Older DECISION records with EXECUTED are shown as "Allowed" with a note.

Acceptance criteria (PROJECT.md §6.6):
- Escalation inbox with evidence, reasons, approve and reject: met
- Audit log viewer: met (paging, chain status, JSONL and PDF export)
- Metrics page: met
- Approve/reject round-trips to the gateway in an e2e test: met at HTTP level against the stub gate. The Integrator adds the browser e2e against the real gate.

Checked by hand, not automated:
- Every page in headless Chrome with the stub gate, light and dark, plus the inbox and detail at 390 px. A decision was made by clicking the button.
- The same with the real `gate` and `erp_mock` as they were on 2026-12-23 (SQLite, `rules_only`): one payment was approved in the browser and executed. The screenshots led to small layout and label changes; those were not re-checked against the real gate.
- After fix round 1: the Verifier's `http.mjs`, `gap.mjs` and `br.mjs` against the new build with their fake gate. The real gate was not run again.

Assumptions made:
- Session: the `X-Session-Id` header wins, then the cookie set by the switcher in the page header, then `default`.
- `docs/interfaces.md` does not fix the `/metrics` keys. The page reads the keys of `gate/service.py` and lists anything else under "Other values".
- Audit `seq` starts at 1 in each session without gaps. "Previous" and "Latest" rely on it.
- A request with neither `Sec-Fetch-Site` nor `Origin` is accepted: it comes from a script, not from a current browser. When `Sec-Fetch-Site` is present it decides alone.
- The audit "Result" column shows the decision, or the execution status for EXECUTION records. The raw `status` is in the row details.

Known issues:
- A browser without `JSON.parse` source access shows rounded digits in the ERP response right after a decision, until the page has refreshed from the server.
- If an export breaks off while streaming, the status is already 200. The export buttons report the failure; a script must check for an incomplete body.
- No login on the approval inbox: anyone who can open the UI can approve under any name. PROJECT.md §6.8 plans a password; add it before a public deployment.
- The CSP allows inline scripts because Next.js needs them without per-request nonces.
- Vendor text is labelled by field name (`notes`, `vendor_ref`, `remit_iban`). A reason that quotes vendor text is shown as plain text but not labelled.
- There is no Dockerfile. `ui` is not in CI yet either, because both are outside this module.

How to use:
- `npm ci && npm run build`, then `GATE_URL=http://localhost:8000 npm start`. `PORT` defaults to 3000. `GATE_URL` is read at run time.
- Docker: copy `.next/standalone` after `npm run build` (static files are already inside) and run `node server.js` with `HOSTNAME=0.0.0.0`. Building needs Node 22.18 or later.
- Without a gate: `npm run stub-gate` in one terminal, `npm run dev` in another.
