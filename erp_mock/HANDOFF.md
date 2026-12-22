## Module: erp_mock
Status: DONE

Built:
- `seed.py`: pure `build_snapshot(seed, patch)`, plus `TAX_RATES` and `make_iban` for other modules
- `tables.py`: SAP-named SQLAlchemy Core tables, all scoped by `session_id`
- `store.py`: all state and behaviour (`ErpStore`), on Postgres or SQLite
- `app.py`: REST, admin, `/health`, with MCP mounted at `/mcp`; `create_app(database_url)` for tests
- `mcp_server.py`: the 11 tools; `schemas.py`, `errors.py`: request bodies and failures
- `openapi.json`: `operationId` equals the tool name; `__main__.py`: entry point

Tests: `pytest tests/erp_mock` → 115 passed / 0 failed (SQLite, real server, real MCP client)
Lint/types: ruff check, ruff format --check and mypy --strict all clean

Also checked once by hand, not in the test suite: the store tests, including the
concurrency tests, on a temporary PostgreSQL 18 (27 passed). The HTTP and MCP layers have
only run on SQLite. Reset takes about 0.06 s on SQLite and 0.25-0.4 s on Postgres.

Acceptance criteria (from PROJECT.md):
- All tools callable via MCP client in tests: met
- Reset is deterministic: met (equal snapshots, and document numbers restart at 1)
- Seed of 50 vendors, 500 POs, matching receipts and invoices: met
- Publishes `openapi.json`: met, and a test fails if it is out of date

Assumptions made (where `docs/interfaces.md` was silent):
- `post_invoice` returns the new `JournalEntry`, not the invoice: it is the only way to
  learn the `entry_id` needed for a reversal. `release_payment` returns the `Payment`;
  `reverse_journal_entry` returns the mirror entry.
- Reversing a reversal, or an entry already reversed, gives 409.
- `unblock` is logged as `unblock_invoice`. It is not in `WRITE_TOOLS`.
- Money in commit-log arguments is a two-place string (`"1234.50"`), so `BadCommit`
  arguments must use that form.
- Only structural checks exist: manual entries must balance (422), amounts must be
  positive (422), and an invoice whose net + tax differs from gross cannot be posted (409).
- Posting with another GL account or tax code changes the journal entry, not the invoice.
- `get_goods_receipt` gives 404 for an unknown PO, and an empty list for a PO without receipts.
- Blank search filters are ignored. Unknown arguments are rejected.
- A patch that deletes a goods receipt missing from the base data is an error (422).

Known issues:
- `search_invoices` without filters returns all 500 invoices, since the contract has no
  limit. That is too much for a small model's context.
- `update_vendor_bank` stores the current time, so `bank_changed_at` differs between runs.
- Sessions are never expired here. The sandbox must call `DELETE /admin/session`.
- No authentication, and the MCP host check is off so containers can reach it by name.
  Do not give this service a public domain.

How to use:
- Run: `DATABASE_URL=... python -m erp_mock` (port 8001; `PORT` and `HOST` override).
  Without `DATABASE_URL`, data is kept in memory and a warning is logged.
- `.env` is not loaded automatically.
- After changing a route: `python -m erp_mock openapi`
- In tests: `create_app("sqlite:///<file>")` under uvicorn, one `X-Session-Id` per test
