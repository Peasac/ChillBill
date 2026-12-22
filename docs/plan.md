# Build plan

| Module | Owner | Depends on | Spec |
|---|---|---|---|
| `shared` | Orchestrator | none | 6.1, 6.9 |
| `erp_mock` | Worker 1 | shared | 6.2 |
| `tasks` | Worker 2 | shared, `erp_mock.seed` | 6.3 |
| `agents` | Worker 3 | shared; fake MCP server until erp_mock lands | 6.4 |
| `gate` | Worker 4 | shared; fake ERP until erp_mock lands | 6.5 |
| `ui` | Worker 5 | gate HTTP API, stubbed | 6.6 |
| `evals` | Worker 6 | shared; stubs for the rest | 6.7 |

Order: foundation, six parallel Workers, a fresh Verifier per module (at most 3 fix
rounds), integration, small eval, deployment prep, then stop for the human.
