# Known issues

## Open, minor

| Module | Issue | Plan |
|---|---|---|
| `erp_mock` | Extreme integers or dates in a reset patch give 500 instead of 422 | Fix during integration |
| `erp_mock` | A lone surrogate or bare `NaN` in a JSON body gives 500 instead of 422 (nothing is written) | Fix during integration |
| `erp_mock` | Unknown REST query parameters are ignored, so a misspelt filter returns every invoice | Fix during integration |
| `erp_mock` | HTTP and MCP layers tested on SQLite only | Cover on Postgres in e2e |

## Accepted

- Different vendors can use the same `vendor_ref`, as in real life. Duplicate checks must compare within one vendor.
