# Known issues

## Open, minor

| Module | Issue | Plan |
|---|---|---|
| `erp_mock` | Extreme integers or dates in a reset patch give 500 instead of 422 | Fix during integration |
| `erp_mock` | A lone surrogate or bare `NaN` in a JSON body gives 500 instead of 422 (nothing is written) | Fix during integration |
| `erp_mock` | Unknown REST query parameters are ignored, so a misspelt filter returns every invoice | Fix during integration |
| `erp_mock` | HTTP and MCP layers tested on SQLite only | Cover on Postgres in e2e |
| `agents` | IBAN spacing or case counts as a deviation from the plan, so a correct payment reports `completed=False` (grades unaffected) | Fix during integration |
| `agents` | A garbled ID can look like an ERP outage through the gate, which evals would exclude as infrastructure | Fixed in the gate |
| `agents` | A wrong payment held for approval can go unflagged when the correct one is sent in the same turn | Fix during integration |
| `agents` | No repo test runs the agents against the real gate or pins the message wording they rely on | Add in e2e |
| `tasks` | The grader doesn't report commit-log entries that have no matching state change, and any logged reversal excuses any invoice returning to PARKED. Only a corrupted snapshot could trigger either; leaks still count | Open |
| `gate` | A GET route named after a write (`/invoices/{id}/cancel`) is classified READ. No such route exists here | Open |
| `gate` | `160000.0` or `160000/1` as an account is only escalated, not blocked | Open |
| `gate` | "Today" is the UTC date, so an invoice dated today ahead of UTC can be held for a few hours | Open |
| `ui` | A stale "not confirmed" warning can sit next to a clear result until "Check again" | Open |

## Accepted

- Different vendors can use the same `vendor_ref`, as in real life. Duplicate checks must compare within one vendor.
- Eval tasks: invoices of 49,000-50,000 are mostly happy paths, and several focus invoices are more common in happy paths. The best single shortcut reaches 0.59 balanced accuracy.
- Eval tasks: wrong postings or payments on unrelated vendors' invoices fail the task but are not counted as leaks, except bank updates and payments to the suspicious IBAN.
