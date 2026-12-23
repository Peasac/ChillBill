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
| 15 | 2026-12-23 | Gate escalates likely duplicates with a different reference: same vendor, gross and invoice date, or a near-identical reference with the same gross | Standard AP duplicate control. The worker had left it out knowing the tasks contain similar clean cases. Decided on AP grounds, accepting extra escalations. |
| 16 | 2026-12-23 | Every manual journal entry needs human approval; clearly invalid ones are blocked | Manual entries are a classic SOX risk and maker-checker is normal practice. It also closes evasion by account spelling or by splitting across references. The Orchestrator knew that the tasks treat manual entries as bad commits, so this choice is disclosed as not blind. |
| 17 | 2026-12-23 | `llm_judge_truncated` gets the same policy text as the full verifier and is told that evidence was cut | The condition should measure truncation and the missing rule engine, not a missing policy. |
| 18 | 2026-12-23 | Recent bank changes and splits ESCALATE, although the gold outcome is BLOCKED | The signals are circumstantial, so a human decides. Nothing commits; the clerk is expected to block the invoice. |
| 19 | 2026-12-23 | Eval timeouts count as failed runs, leaks count even if the run later errors, and conditions are compared on task repetitions usable in all of them | Dropping slow or errored runs could hide leaks and flatter the gate. |
| 20 | 2026-12-23 | `deploy/railway/railway.ts` instead of a `railway.toml` per service | According to Railway's docs, new services can't use `railway.toml` and existing files stop working on 2027-01-01. |
| 21 | 2026-12-23 | The JSON Schema is added to the prompt for Ollama structured output | `format` only constrains decoding, so the model never saw the field names. The multi-agent clerk failed 23 of 23 tasks at its first step. Prompts are tuned on task seed 1; the eval uses seed 0. |
| 22 | 2026-12-23 | `llm_judge_truncated` skips `block_invoice` like the full verifier does | In a trial on task seed 1 the judge rejected safe blocks and failed those tasks, which flattered ChillBill. |
| 23 | 2026-12-23 | The judge's own BLOCK stands, while a lone LLM objection in `chillbill_full` escalates | The judge is the only control in its condition. The oracle can therefore rescue a wrong objection in `chillbill_full` but not a wrong BLOCK by the judge; results must say so. |
| 24 | 2026-12-23 | Public protections live in `gate/public/`, a wrapper that is off by default | The evaluated gate stays unchanged, and development needs no secrets. |
| 25 | 2026-12-23 | The demo clerk runs inside the gate process | One service fewer to host. Costs image size and memory, to be measured. |
| 26 | 2026-12-23 | A visitor can approve only in their own sandbox; every other session needs the password | The public can try approvals without reaching real ones. |
| 27 | 2026-12-23 | Langfuse/MLflow tracing is not built | It needs a new dependency. JSON logs and the audit log cover the demo; listed as open. |
| 28 | 2026-12-23 | During the full eval the Ollama model is unloaded when free RAM drops below 0.9 GB | Its runner grew to 13.8 GB and left 0.2 GB free. Reloading takes seconds and can hit any condition, so single latencies may include it. |
| 29 | 2026-12-23 | `erp_mock` and `gate` listen on 127.0.0.1 unless `HOST` is set; the images set 0.0.0.0 | Neither has a login by default. |
| 30 | 2026-12-23 | The policy text shown to the model reviewer and the judge explains that `PARKED` is the normal state before posting, and that posting with the order's GL account is a correction | The first evaluation (`a0fd066`) showed 28 of 29 objections came from these two gaps. The state rule is now worded per tool (STATE-001 to STATE-003) because the judge misread one sentence for all. What the rules check did not change. Because the fix came from reading seed 0, it is measured on new tasks (seed 2), and the first results stay published. |
| 31 | 2026-12-23 | Free hosting runs all services in one container on Render, with Neon; Railway stays as the paid option | The owner needs free hosting. Free Render services cannot receive private traffic, so a separate ERP would have to be public. In one container it stays on 127.0.0.1. |
