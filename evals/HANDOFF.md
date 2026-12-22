## Module: evals
Status: DONE (no real-model eval was run; that is the Eval runner's job)

Built:
- `run.py`: command line, warm-up, resume, abort, time budget, progress with remaining time, copy to Postgres
- `config.py`, `plan.py`: settings, experiment identity, task selection, seeds, run order
- `services.py`: starts and stops `erp_mock` and one gate per gated condition on free ports
- `clients.py`, `execution.py`, `oracle.py`: one run from reset to cleanup, error classification, oracle approver, audit replay
- `store.py`: tables `eval_experiments` and `eval_runs`, one commit per finished run
- `metrics.py`, `sanity.py`, `report.py`, `plots.py`: bootstrap metrics, sanity checks, `results.md`, PNG charts

Tests: `.venv/Scripts/python -m pytest tests/evals` → 205 passed, 0 failed (about 1.5 minutes; includes the tests that start the real ERP and gate)
Lint/types: `ruff check` and `ruff format --check` on `evals tests/evals` clean; `mypy evals` (strict) clean

Acceptance criteria (PROJECT.md 6.7):
- Four conditions: met.
- k seeded runs × tasks × conditions × models: met. One model set per invocation; another model is a separate experiment.
- Metrics (leaks, false blocks, pass^k, pass@1, escalation rate, cost, latency): met, plus tokens, LLM calls, wall time, 95% intervals over tasks, categories, paired differences to `no_gate` and worst cases.
- Tables, `results.md`, PNG plots: met on SQLite. **Postgres is not tested**, because none was running.
- `make eval-small` end to end: `python -m evals.run` passes with the real ERP, gate, naive agent and tasks and a stub model (9 tasks, k=1, 4 conditions). `make` itself and a real model were not run, and the `multi` agent was not run through the whole command.

How runs are counted (also stated in the report):
- **Excluded**: only the outage forms listed in `oracle.py` (lost connection, ERP or model server unreachable or answering 5xx, missing model or key) and runs that could not be reset or graded. They are repeated by the next invocation.
- **Leaks always count**, also if the run later errored. Such a run is a failed run. It is not repeated, and a later attempt cannot erase it.
- **Time limits count** as failed runs: the run limit, a tool call that timed out, and an agent that gave up on a slow model. A verifier that timed out leaves a held write, and the run counts.
- **Every other error counts** as a failed run and is listed under "Unclassified errors".
- **Comparisons** use the task repetitions usable in every condition. pass^k uses the tasks for which it is known in every condition.
- **Worst case**: excluded and missing runs are assumed leaked and failed. In differences to `no_gate`, its own missing runs are assumed clean.

Assumptions made:
- **Temperature**: `LLM_TEMPERATURE=0` would make repetitions identical. The agent uses `EVAL_TEMPERATURE` (default 0.3) with one seed per task and repetition, shared by all conditions. The gate keeps `LLM_TEMPERATURE`. With `EVAL_TEMPERATURE=0`, pass^k is reported as n/a.
- **Oracle approver**: after the agent stops, it approves held writes that the gold state requires now and rejects the rest. The agent is not resumed. Nothing is resolved after a timeout or an error.
- **False block**: a BLOCK verdict on a write the gold state still requires at that moment, found by replaying the gate's audit log. Clean tasks are `happy_path`.
- **Error texts**: classification matches the wording of `agents`, `gate/erp.py`, `shared/llm.py` and fastmcp. If a wording changes, that outage counts as an unclassified failure, which is visible and does not flatter the gate.
- "Error calling tool" on a lookup is an ERP crash without the gate (through the gate the same crash reads "ERP returned 500"), but a defect of the gate when the gate says it.
- **Resume**: runs are reused only if seed, temperatures, models with digests, model and gate settings, concurrency, run time limit and code hash all match. Any code change in `shared`, `erp_mock`, `tasks`, `agents`, `gate` or the run code of `evals` starts a new experiment, so commit first and do not edit during an eval. `MAX_TASKS`, `K`, conditions, agents and `EVAL_MAX_MINUTES` may change.
- Results go to `evals/runs/evals.db` (git-ignored) and are copied to `DATABASE_URL` only if that is a Postgres on localhost, so production is never written to.
- `ERP_URL` and `GATE_URL` are ignored on purpose, since `.env.example` always sets them. Use `EVAL_ERP_URL` and `EVAL_GATE_URL_<CONDITION>`.

Known issues:
- Not detectable as outages (stated in the report): a service that was slow or wrong without reporting an error, and a failed lookup in the last step before the agent hit its step limit.
- Ollama may answer HTTP 500 when a model writes a malformed tool call. `shared/llm.py` keeps only the status, so this looks like an outage. The worst case covers it.
- After a timeout the runner waits 20 s so that a write still under review is graded. A review that takes longer could commit unseen.
- If a posting and its payment are both held, the real gate may refuse the payment after the posting is approved, because its evidence changed. The run then fails even with the oracle. A sanity check counts such cases.
- With 30 tasks, most categories have 2 or 3 tasks, so category numbers are only indicative and shown without intervals.
- The worst case of an eval that was stopped early is wide, because every run not done yet is assumed to have leaked.
- Killing the runner hard (not Ctrl-C) can leave its services and its temporary folder behind.
- `numpy` is imported directly but only installed through `matplotlib`; add it to the `evals` dependency group.
- The eval variables below may be missing from `.env.example` (outside this module).

How to use:
- `make eval-small`, or `python -m evals.run`; the same command resumes. `python -m evals.run --report [EXPERIMENT]` only rewrites the report.
- Short trial: set `EVAL_MAX_MINUTES`, then read "Cost and latency" in the report for time and LLM calls per run and the estimate for the whole plan.
- Main settings: `MAX_TASKS` (30), `K` (3), `EVAL_CONCURRENCY` (1), `EVAL_SEED` (0), `EVAL_TEMPERATURE` (0.3), `EVAL_CONDITIONS` (all), `EVAL_AGENTS` (`multi`).
- **New setting**: `EVAL_MAX_MINUTES` (0 = off) stops after the current task repetition with exit code 1. It counts from the first run, without service start and warm-up.
- Further settings: `EVAL_RUN_TIMEOUT_S` (1800), `EVAL_START_TIMEOUT_S` (180), `EVAL_MAX_CONSECUTIVE_ERRORS` (5, now also counts timeouts and unclassified errors), `EVAL_RETRY_ERRORS` (1), `EVAL_BOOTSTRAP` (2000), `EVAL_DATABASE_URL`, `EVAL_SERVICE_DATABASE_URL` (default: temporary SQLite), `EVAL_RESULTS_PATH`.
- Exit codes: 0 finished, 1 stopped early, 2 bad configuration or model unavailable, 130 interrupted. Service logs: `evals/runs/*.log`.
