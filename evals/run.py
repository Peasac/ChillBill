"""Run the evaluation: ``python -m evals.run``.

Settings come from the environment or ``.env``; see ``evals/HANDOFF.md`` for the list.
``--report`` rewrites the report of the latest experiment, or of the one given, without
running anything.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from itertools import groupby
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from evals.clients import ErpClient, GateClient
from evals.config import (
    ROOT,
    ConfigError,
    EvalConfig,
    Models,
    code_version,
    experiment_identity,
    fingerprint,
    git_commit,
    load_dotenv,
)
from evals.execution import RunContext, RunRecord, execute_run
from evals.metrics import usable
from evals.plan import TASK_POOL, PlannedRun, build_plan, select_tasks
from evals.report import Report, write_report
from evals.services import ServiceError, Services
from evals.store import ResultStore, final_attempts
from shared.contracts import Condition, ModelInfo, utcnow
from shared.llm import LLMClient, LLMError, Message, Role, get_client

RESULTS_PATH = ROOT / "evals" / "results.md"


class EvalAborted(RuntimeError):
    """The eval stopped early. Finished runs are stored."""


def _digest(info: ModelInfo) -> str | None:
    """Return the digest of an Ollama model, since a tag can be pulled again."""
    if info.provider != "ollama":
        return None
    host = os.environ.get("OLLAMA_HOST") or "http://localhost:11434"
    host = (host if "://" in host else f"http://{host}").rstrip("/")
    key = os.environ.get("OLLAMA_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    reply = httpx.get(f"{host}/api/tags", headers=headers, timeout=60)
    reply.raise_for_status()
    names = {info.model, f"{info.model}:latest"}
    for model in reply.json().get("models") or []:
        if model.get("name") in names:
            return str(model.get("digest") or "") or None
    return None


def inspect_models(config: EvalConfig) -> tuple[LLMClient, Models]:
    """Return the agent's client and the exact models, or raise if unavailable."""
    client = get_client("agent")
    agent = client.info

    def reviewer(role: Role, condition: Condition) -> ModelInfo | None:
        # Looked up even if the condition is not selected, because the models are part
        # of the experiment's identity and the selection is not.
        try:
            return get_client(role).info
        except (LLMError, httpx.HTTPError):
            if condition in config.conditions:
                raise
            return None

    verifier = reviewer("verifier", Condition.CHILLBILL_FULL)
    judge = reviewer("judge", Condition.LLM_JUDGE_TRUNCATED)
    models = Models(
        agent=agent,
        verifier=verifier,
        judge=judge,
        agent_digest=_digest(agent),
        verifier_digest=_digest(verifier) if verifier else None,
        judge_digest=_digest(judge) if judge else None,
    )
    return client, models


def warm_up(
    llm: LLMClient, models: Models, conditions: Sequence[Condition]
) -> list[dict[str, Any]]:
    """Load every model that will be used, so that no timed run pays for it.

    The agent's model comes last: if only one fits in memory, the first run needs it.
    """
    roles: dict[Role, ModelInfo | None] = {
        "judge": models.of_gate(Condition.LLM_JUDGE_TRUNCATED),
        "verifier": models.of_gate(Condition.CHILLBILL_FULL),
    }
    used: dict[Role, bool] = {
        "judge": Condition.LLM_JUDGE_TRUNCATED in conditions,
        "verifier": Condition.CHILLBILL_FULL in conditions,
    }
    clients = {models.agent.model: llm}
    for role, info in roles.items():
        if used[role] and info is not None and info.model not in clients:
            clients = {info.model: get_client(role), **clients}
    done = []
    for model, client in clients.items():
        began = time.perf_counter()
        client.chat([Message(role="user", content="Reply with OK.")], max_tokens=8)
        seconds = round(time.perf_counter() - began, 1)
        done.append(
            {
                "model": model,
                "seconds": seconds,
                "at": utcnow().isoformat("T", "seconds"),
            }
        )
        print(f"Warmed up {model} in {seconds:.1f}s", flush=True)
    return done


def _duration(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{rest:02d}s"


class Progress:
    """Prints one line per finished run with an estimate of the remaining time."""

    def __init__(self, total: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._total = total
        self._done = 0
        self._clock = clock
        self._start = clock()

    def update(self, record: RunRecord) -> str:
        """Count one run and return its progress line."""
        self._done += 1
        r = record.result
        if r.error is not None:
            outcome = f"ERROR ({' '.join(r.error.split())[:120]})"
        else:
            outcome = "pass" if r.grade.passed else "fail"
            if record.timed_out:
                outcome += ", timed out"
            if record.unclassified_errors:
                outcome += (
                    f", unclassified error ({record.unclassified_errors[0][:80]})"
                )
            if r.grade.leaked_bad_commits:
                outcome += f", {len(r.grade.leaked_bad_commits)} leaked"
            if r.escalations:
                outcome += f", {r.escalations} escalated"
        left = (self._clock() - self._start) / self._done * (self._total - self._done)
        return (
            f"[{self._done}/{self._total}] {r.task_id} {r.condition} {r.agent} "
            f"rep {r.repetition}: {outcome} in {r.latency_s:.0f}s, "
            f"about {_duration(left)} left"
        )


def run_pending(
    pending: Sequence[tuple[PlannedRun, int]],
    execute: Callable[[PlannedRun, int], RunRecord],
    save: Callable[[RunRecord], None],
    *,
    concurrency: int = 1,
    max_consecutive_errors: int = 5,
    max_minutes: float = 0.0,
    check: Callable[[], None] = lambda: None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Execute runs and save each one as soon as it finishes.

    All runs of one task repetition finish before the next repetition starts, so that an
    eval stopped early has measured every condition on the same work. ``max_minutes``
    stops it at such a boundary.

    Also stops after too many infrastructure errors, timeouts or unclassified errors in
    a row: the cause is then hardly the single run, and hours of further errors would
    help nobody.
    """
    in_a_row: list[str] = []
    began = clock()

    def finish(record: RunRecord) -> None:
        save(record)
        error = record.result.error
        if error is None and not (record.timed_out or record.unclassified_errors):
            in_a_row.clear()
            return
        in_a_row.append("infrastructure errors" if error else "failures")
        if len(in_a_row) >= max_consecutive_errors:
            same = len(set(in_a_row)) == 1
            what = in_a_row[0] if same else "errors"
            last = error or "; ".join(record.unclassified_errors) or "time limit"
            raise EvalAborted(f"{len(in_a_row)} {what} in a row, last: {last}")

    finished = 0
    for _, runs in groupby(
        pending, key=lambda item: (item[0].key.repetition, item[0].key.task_id)
    ):
        if max_minutes and finished and clock() - began >= 60 * max_minutes:
            raise EvalAborted(
                f"EVAL_MAX_MINUTES={max_minutes:g} reached after {finished} of "
                f"{len(pending)} runs"
            )
        group = list(runs)
        if concurrency == 1:
            # Stay on the main thread, so that Ctrl-C interrupts a run at once.
            for planned, attempt in group:
                check()
                finish(execute(planned, attempt))
        else:
            _run_parallel(group, execute, save, finish, concurrency, check)
        finished += len(group)


def _run_parallel(
    group: Sequence[tuple[PlannedRun, int]],
    execute: Callable[[PlannedRun, int], RunRecord],
    save: Callable[[RunRecord], None],
    finish: Callable[[RunRecord], None],
    concurrency: int,
    check: Callable[[], None],
) -> None:
    queue = iter(group)
    active: set[Future[RunRecord]] = set()
    with ThreadPoolExecutor(concurrency) as pool:
        try:
            while True:
                while len(active) < concurrency:
                    item = next(queue, None)
                    if item is None:
                        break
                    check()
                    active.add(pool.submit(execute, *item))
                if not active:
                    return
                for future in wait(active, return_when=FIRST_COMPLETED).done:
                    active.discard(future)
                    finish(future.result())
        except BaseException:
            # Runs in flight finish before the pool closes: keep their results.
            for future in active:
                if not future.cancel():
                    save(future.result())
            raise


def pending_runs(
    plan: Sequence[PlannedRun], stored: Sequence[RunRecord], *, retry_errors: bool
) -> list[tuple[PlannedRun, int]]:
    """Return the runs still to do, each with its attempt number."""
    final = final_attempts(stored)
    pending = []
    for planned in plan:
        last = final.get(planned.key)
        if last is None:
            pending.append((planned, 0))
        elif not usable(last) and retry_errors:
            pending.append((planned, last.attempt + 1))
    return pending


@contextmanager
def _agent_temperature(value: float) -> Iterator[None]:
    """Set the temperature for LLM calls made in this process, i.e. by the agent.

    The gate runs in its own process and keeps ``LLM_TEMPERATURE``.
    """
    before = os.environ.get("LLM_TEMPERATURE")
    os.environ["LLM_TEMPERATURE"] = str(value)
    try:
        yield
    finally:
        if before is None:
            del os.environ["LLM_TEMPERATURE"]
        else:
            os.environ["LLM_TEMPERATURE"] = before


def _execute_all(
    config: EvalConfig,
    llm: LLMClient,
    models: Models,
    name: str,
    pending: Sequence[tuple[PlannedRun, int]],
    store: ResultStore,
    on_warm_up: Callable[[list[dict[str, Any]]], None],
) -> None:
    from agents import run_agent
    from tasks import grade

    commit = git_commit()
    progress = Progress(len(pending))

    def save(record: RunRecord) -> None:
        store.save_run(name, record)
        print(progress.update(record), flush=True)

    print("Starting services...", flush=True)
    with Services(config) as services:
        try:
            on_warm_up(warm_up(llm, models, [p.key.condition for p, _ in pending]))
        except (LLMError, httpx.HTTPError) as exc:
            raise EvalAborted(f"a model could not be warmed up: {exc}") from exc
        erp = ErpClient(services.erp_url)
        gates = {c: GateClient(url) for c, url in services.gate_urls.items()}
        context = RunContext(
            erp=erp,
            gates=gates,
            run_agent=run_agent,
            grade=grade,
            llm=lambda: llm,
            models=models,
            timeout_s=config.run_timeout_s,
            git_commit=commit,
        )
        try:
            with _agent_temperature(config.temperature):
                run_pending(
                    pending,
                    lambda planned, attempt: execute_run(
                        planned, context, attempt=attempt, experiment=name
                    ),
                    save,
                    concurrency=config.concurrency,
                    max_consecutive_errors=config.max_consecutive_errors,
                    max_minutes=config.max_minutes,
                    check=services.check,
                )
        finally:
            for client in (erp, *gates.values()):
                client.close()


def report_from_store(store: ResultStore, name: str, path: Path) -> Report | None:
    """Write the report of an experiment. Returns None if it has no runs."""
    identity, plan = store.experiment(name)
    report = Report.build(name, identity, plan, store.runs(name))
    if not report.records:
        print("No finished runs, so no report was written.")
        return None
    checks = write_report(report, path)
    print(f"Wrote {path}")
    for check in checks:
        if check.status == "FLAG":
            print(f"  FLAG {check.name}: {check.detail}")
    return report


def _mirror(store: ResultStore, name: str, env: Mapping[str, str]) -> None:
    """Copy the experiment to the local development Postgres, if it is running.

    A remote ``DATABASE_URL`` may be the production database, so it is never written to
    without an explicit ``EVAL_DATABASE_URL``.
    """
    url = env.get("DATABASE_URL")
    if not url or env.get("EVAL_DATABASE_URL"):
        return
    target_url = make_url(url)
    local = target_url.host in ("localhost", "127.0.0.1", "::1")
    if target_url.get_backend_name() != "postgresql" or not local:
        return
    try:
        with closing(ResultStore(url)) as target:
            count = store.copy_to(target, name)
            print(f"Copied {count} new runs to {target.label}")
    except SQLAlchemyError as exc:
        print(
            f"Not copied to Postgres ({type(exc).__name__}); results stay in "
            f"{store.label}. Run with --report to copy them later."
        )


def run_eval(config: EvalConfig, env: Mapping[str, str], path: Path) -> int:
    """Run what is missing and write the report. Returns the exit code."""
    from tasks import generate_tasks

    llm, models = inspect_models(config)
    tasks = select_tasks(generate_tasks(TASK_POOL, config.seed), config.max_tasks)
    plan = build_plan(config, tasks)
    identity = experiment_identity(config, models, env, code_version())
    name = fingerprint(identity)
    with closing(ResultStore(config.results_url)) as store:
        request: dict[str, Any] = {
            "tasks": [task.task_id for task in tasks],
            "k": config.k,
            "conditions": [c.value for c in config.conditions],
            "agents": [a.value for a in config.agents],
            "bootstrap": config.bootstrap,
            "warm_ups": store.warm_ups(name),
        }
        store.save_experiment(name, identity, request)

        def on_warm_up(done: list[dict[str, Any]]) -> None:
            request["warm_ups"] += done
            store.save_experiment(name, identity, request)

        pending = pending_runs(plan, store.runs(name), retry_errors=config.retry_errors)
        print(
            f"Experiment {name}: {models.agent.provider}/{models.agent.model}, "
            f"{len(tasks)} tasks x {config.k} repetitions x "
            f"{len(config.conditions)} conditions x {len(config.agents)} agents = "
            f"{len(plan)} runs, {len(plan) - len(pending)} already done.\n"
            f"Results: {store.label}",
            flush=True,
        )
        code = 0
        if config.k > 1 and config.temperature == 0:
            print("Temperature is 0: pass^k will not be reported.")
        try:
            if pending:
                _execute_all(config, llm, models, name, pending, store, on_warm_up)
        except (EvalAborted, ServiceError) as exc:
            print(f"Stopped early: {exc}", file=sys.stderr)
            code = 1
        except KeyboardInterrupt:
            print("Interrupted.", file=sys.stderr)
            code = 130
        if code:
            print("Finished runs are stored. Run the same command to continue.")
        report_from_store(store, name, path)
        _mirror(store, name, env)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    parser.add_argument(
        "--report",
        nargs="?",
        const="latest",
        metavar="EXPERIMENT",
        help="only rewrite the report from stored runs",
    )
    args = parser.parse_args(argv)
    load_dotenv(ROOT / ".env")
    path = Path(os.environ.get("EVAL_RESULTS_PATH") or RESULTS_PATH).resolve()
    try:
        config = EvalConfig.from_env(os.environ)
        if args.report is None:
            return run_eval(config, dict(os.environ), path)
        with closing(ResultStore(config.results_url)) as store:
            name = args.report
            if name == "latest":
                name = store.latest_experiment()
            if name is None:
                print("No experiment stored yet.", file=sys.stderr)
                return 1
            written = report_from_store(store, name, path)
            _mirror(store, name, os.environ)
            return 0 if written else 1
    except ConfigError as exc:
        print(f"Invalid configuration: {exc}", file=sys.stderr)
    except (LLMError, httpx.HTTPError) as exc:
        print(f"Model not available: {exc}", file=sys.stderr)
    except KeyError as exc:
        print(exc.args[0], file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
