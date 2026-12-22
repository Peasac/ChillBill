# Decisions

| # | Date | Decision | Reason |
|---|---|---|---|
| 1 | 2026-12-23 | `AGENT_MODEL`, `VERIFIER_MODEL` and `JUDGE_MODEL` = `qwen3.5:4b` (Q4_K_M) | Machine: RTX 3050 6 GB, 16 GB RAM. Fits fully in VRAM (3.4 GB) with native tools. One shared model avoids reload swaps. |
| 2 | 2026-12-23 | `qwen3.5:9b` rejected | Only 55% fits in VRAM: 10-13 tok/s and 47 s for one verdict, against 7 s for the 4B. |
| 3 | 2026-12-23 | `SMOKE_MODEL` = `llama3.2:3b` | Fast and passes the tool-call and JSON smoke tests. |
| 4 | 2026-12-23 | Rules do all arithmetic and comparisons; the LLM gets computed facts and may only tighten a rule verdict | In the smoke test every local model allowed a 20% price variance against a 2% tolerance. |
| 5 | 2026-12-23 | Verdict JSON sent to the LLM puts `reasons` before `decision` | The model should reason before it commits to a decision. |
| 6 | 2026-12-23 | Judge equals verifier; grading is deterministic state comparison | No LLM grades results, so the shared model cannot bias them. |
| 7 | 2026-12-23 | ERP and gate are session-scoped by `X-Session-Id` from the start | Evals and the public sandbox both need isolation. |
| 8 | 2026-12-23 | Snapshots include a commit log | Leaks stay detectable even when a bad write is later reversed. |
| 9 | 2026-12-23 | Unit tests use SQLite, integration uses Postgres | Tests run without Docker and use less memory. |
| 10 | 2026-12-23 | Ollama context overflow raises an error | Ollama silently drops old tokens, which would hide evidence from the verifier. |
| 11 | 2026-12-23 | Production database is Neon; local development, evals and compose use `postgres:17-alpine` | Human's choice. Neon scales to zero for an idle demo. Local Postgres keeps evals free of network noise and compose self-contained. Use the direct connection string, and tolerate cold starts and dropped idle connections (`pool_pre_ping`). |
| 12 | 2026-12-23 | Keep images small: slim multi-stage builds, shared Python base layers, per-service dependency groups (`agents`, `evals`), Next.js standalone output, strict `.dockerignore` | Human's request; about 7 GB of disk is free. Report measured sizes in the integration handoff. |
| 13 | 2026-12-23 | Contract change: `GateStatus.ALLOWED` added, for audit DECISION records only | The gate had to log `EXECUTED` before calling the ERP, so the audit log claimed something that had not happened yet. Affects `gate` (write it), `ui` (show it) and `evals` (audit replay). |
| 14 | 2026-12-23 | Gate rules may not be derived from `tasks/` | Otherwise the eval measures fit to its own generator. The gate worker disclosed early exposure and reverted two rules; an independent verifier reviews the policy. |
