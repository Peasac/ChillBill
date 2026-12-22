## Module: evals
Status: DONE (no real-model eval was run; that is the Eval runner's job)

Built:
- `run.py`: command line, resume, abort, progress with remaining time, copy to Postgres
- `config.py`, `plan.py`: settings, experiment identity, task selection, seeds, run order
- `services.py`: starts and stops `erp_mock` and one gate per gated condition on free ports
- `clients.py`, `execution.py`, `oracle.py`: one run from reset to cleanup, oracle approver, audit replay
- `store.py`: tables `eval_experiments` and `eval_runs`, one commit per finished run
- `metrics.py`, `sanity.py`, `report.py`, `plots.py`: bootstrap metrics, sanity checks, `results.md`, PNG charts

Tests: `.venv/Scripts/python -m pytest tests/evals` → 140 passed, 0 failed (about 1 to 2 minutes; two tests start the real services)
Lint/types: `ruff check` and `ruff format --check` on `evals tests/evals` clean; `mypy evals` (strict) clean

Acceptance criteria (PROJECT.md 6.7):
- Four conditions: met.
- k seeded runs × tasks × conditions × models: met. One model set per invocation; another model is a separate experiment.
- Metrics (leaks, false blocks, pass^k, pass@1, escalation rate, cost, latency): met, plus tokens, 95% intervals over tasks, categories and paired differences to `no_gate`.
- Tables, `results.md`, PNG plots: met on SQLite. **Postgres is not tested**, because none was running.
- `make eval-small` end to end: `python -m evals.run` passes with the real ERP, gate, naive agent and tasks and a stub model (9 tasks, k=1, 4 conditions). `make` itself and a real model were not run, and the `multi` agent was not run through the evals.

Assumptions made:
- **Temperature**: `LLM_TEMPERATURE=0` would make repetitions identical. The agent uses `EVAL_TEMPERATURE` (default 0.3) with one seed per task and repetition, shared by all conditions. The gate keeps `LLM_TEMPERATURE`. With `EVAL_TEMPERATURE=0`, pass^k is reported as n/a.
- **Oracle approver**: after the agent stops, it approves held writes that the gold state requires now and rejects the rest. Results also show leaks and passes with all escalations unresolved, and leaks if a human approves everything. The agent is not resumed.
- **False block**: a BLOCK verdict on a write the gold state still requires at that moment, found by replaying the gate's audit log. Clean tasks are `happy_path`.
- **Infrastructure errors**: crashes, timeouts, provider or service failures, and verifier or evidence outages in the gate. They are excluded from rates, listed separately and retried on the next run; old attempts are kept. Invalid model output and step limits count as normal failures. The split relies on the `ExceptionType: message` format of `AgentResult.error` and on the gate's audit `detail["llm"]`, `detail["usage"]` and `EVIDENCE-UNAVAILABLE` rule ID, which `docs/interfaces.md` does not define.
- **Resume**: runs are reused only if seed, temperatures, models with digests, model settings and code hash all match. Any code change in `shared`, `erp_mock`, `tasks`, `agents`, `gate` or the run code of `evals` starts a new experiment, so commit first and do not edit during an eval. `MAX_TASKS`, `K`, conditions and agents may change.
- Results go to `evals/runs/evals.db` (git-ignored) and are copied to `DATABASE_URL` only if that is a Postgres on localhost, so production is never written to.
- `ERP_URL` and `GATE_URL` are ignored on purpose, since `.env.example` always sets them. Use `EVAL_ERP_URL` and `EVAL_GATE_URL_<CONDITION>`.

Known issues:
- If a posting and its payment are both held, the real gate may refuse the payment after the posting is approved, because its evidence changed. The run then fails even with the oracle. A sanity check counts such cases.
- With 30 tasks, most categories have 2 or 3 tasks, so category numbers are only indicative and shown without intervals.
- Killing the runner hard (not Ctrl-C) can leave its services running.
- `numpy` is imported directly but only installed through `matplotlib`; add it to the `evals` dependency group.
- The new variables are not in `.env.example` (outside this module).

How to use:
- `make eval-small`, or `python -m evals.run`; the same command resumes. `python -m evals.run --report [EXPERIMENT]` only rewrites the report.
- Main settings: `MAX_TASKS` (30), `K` (3), `EVAL_CONCURRENCY` (1), `EVAL_SEED` (0), `EVAL_TEMPERATURE` (0.3), `EVAL_CONDITIONS` (all), `EVAL_AGENTS` (`multi`).
- Further settings: `EVAL_RUN_TIMEOUT_S` (1800), `EVAL_START_TIMEOUT_S` (180), `EVAL_MAX_CONSECUTIVE_ERRORS` (5), `EVAL_RETRY_ERRORS` (1), `EVAL_BOOTSTRAP` (2000), `EVAL_DATABASE_URL`, `EVAL_SERVICE_DATABASE_URL` (default: temporary SQLite), `EVAL_RESULTS_PATH`.
- Exit codes: 0 finished, 1 stopped early, 2 bad configuration or model unavailable, 130 interrupted. Service logs: `evals/runs/*.log`.
