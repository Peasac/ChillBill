"""Runs the clerk through the gate on a prepared example, for one sandbox visitor.

The examples in ``demo_tasks.json`` hold a prompt and ERP data only. They come from
``tasks`` through ``deploy/make_demo_tasks.py``, which leaves the gold outcome behind,
so this service does not have it.

The agent reaches the gate over MCP like any other client, at an address that is valid
for its run only. That address also shows this module every step.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field
from sqlalchemy import Engine, select

from gate.public.budget import Budget
from gate.public.sandbox import ErpAdmin, Sandbox
from gate.public.settings import Settings
from gate.storage import audit_heads
from gate.verifier import LlmFactory
from shared.contracts import AgentKind, Contract, ModelInfo, ResetRequest, utcnow
from shared.llm import BudgetExceeded, LLMClient, LLMResponse, Message, ToolSpec

logger = logging.getLogger(__name__)

PATH = "/demo/mcp/"
MAX_STEPS = 60
_MAX_TEXT = 300


class DemoRefused(Exception):
    """The run was not started. ``reason`` is one of the codes the UI explains."""

    def __init__(self, reason: str, message: str, status: int) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status


class Example(Contract):
    """One prepared request. ``setup`` never leaves the server."""

    id: str
    title: str
    description: str
    prompt: str
    setup: ResetRequest


class Step(Contract):
    """One tool call of the clerk. ``status`` is the gate's for a write."""

    tool: str
    args: dict[str, Any]
    status: str = "RUNNING"
    reasons: list[str] = Field(default_factory=list)
    approval_id: str | None = None


class RunState(StrEnum):
    """Progress of a run."""

    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class DemoRun(Contract):
    """What a visitor sees of a run. ``after_seq`` is where its audit records start."""

    example: str
    state: RunState = RunState.RUNNING
    started_at: datetime = Field(default_factory=utcnow)
    model_calls: int = 0
    steps: list[Step] = Field(default_factory=list)
    message: str | None = None
    problem: str | None = None
    after_seq: int = 0


BUDGET_PROBLEM = (
    "Today's budget for the language model is used up, so nothing more is sent to it. "
    "It starts again at 00:00 UTC."
)


def load_examples() -> dict[str, Example]:
    """Read the prepared examples."""
    path = Path(__file__).with_name("demo_tasks.json")
    rows = json.loads(path.read_text(encoding="utf-8"))
    return {row["id"]: Example.model_validate(row) for row in rows}


class _RunLLM:
    """Counts the model calls of one run and stops them once the run is over."""

    def __init__(self, inner: LLMClient, run: DemoRun) -> None:
        self._inner = inner
        self._run = run
        self.budget_reached = False

    @property
    def info(self) -> ModelInfo:
        return self._inner.info

    def chat(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSpec] | None = None,
        schema: dict[str, Any] | None = None,
        seed: int | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        # A thread outlives the timeout of its run, and would go on retrying.
        if self._run.state is not RunState.RUNNING:
            raise RuntimeError("the run is over")
        try:
            reply = self._inner.chat(
                messages, tools=tools, schema=schema, seed=seed, max_tokens=max_tokens
            )
        except BudgetExceeded:
            self.budget_reached = True
            raise
        self._run.model_calls += 1
        return reply


class Demo:
    """Starts runs and keeps the latest one of each session, in memory."""

    def __init__(
        self,
        engine: Engine,
        erp: ErpAdmin,
        sandbox: Sandbox,
        budget: Budget,
        settings: Settings,
        llm_factory: LlmFactory,
    ) -> None:
        # Imported here: only the gate image has the agents and their dependencies.
        from agents import run_agent

        self._run_agent = run_agent
        self._engine = engine
        self._erp = erp
        self._sandbox = sandbox
        self._budget = budget
        self._timeout = settings.demo_timeout_s
        self._max = settings.demo_concurrent
        self._base = f"http://127.0.0.1:{settings.port}{PATH}"
        self._llm_factory = llm_factory
        self._lock = threading.Lock()
        self._runs: dict[str, DemoRun] = {}
        self._tokens: dict[str, tuple[str, DemoRun]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self.examples = load_examples()

    def latest(self, session_id: str) -> DemoRun | None:
        """Return the session's latest run."""
        return self._runs.get(session_id)

    def forget(self, session_ids: Sequence[str]) -> None:
        """Drop the runs of sessions that were cleaned up."""
        for session_id in session_ids:
            self._runs.pop(session_id, None)

    def check(self, example_id: str) -> None:
        """Refuse a run that could not do anything, before it counts as one."""
        if example_id not in self.examples:
            raise DemoRefused("unknown_example", "There is no such example.", 422)
        if self._budget.status()["exhausted"]:
            raise DemoRefused("budget", BUDGET_PROBLEM, 503)

    async def start(self, session_id: str, example_id: str) -> DemoRun:
        """Start a run in the background. Needs a live session.

        Raises:
            DemoRefused: if the session has a run already, or too many are going on.
        """
        run = DemoRun(example=example_id)
        with self._lock:
            latest = self._runs.get(session_id)
            if latest is not None and latest.state is RunState.RUNNING:
                raise DemoRefused("running", "A demo is already running.", 409)
            if len(self._tokens) >= self._max:
                raise DemoRefused(
                    "demo_busy", "Other visitors are running the demo right now.", 503
                )
            token = secrets.token_urlsafe(32)
            self._tokens[token] = (session_id, run)
            self._runs[session_id] = run
        hold = self._sandbox.using(session_id)
        try:
            hold.__enter__()
        except BaseException:
            self._finish(token, run, "The sandbox has ended.")
            raise
        task = asyncio.create_task(
            self._run(token, session_id, run, self.examples[example_id], hold)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return run

    async def stop(self) -> None:
        """Cancel every run, for shutdown."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _finish(self, token: str, run: DemoRun, problem: str | None) -> None:
        with self._lock:
            self._tokens.pop(token, None)
            run.state = RunState.FAILED if problem else RunState.DONE
            run.problem = problem

    async def _run(
        self,
        token: str,
        session_id: str,
        run: DemoRun,
        example: Example,
        hold: AbstractContextManager[None],
    ) -> None:
        problem: str | None = "The demo was interrupted."
        try:
            async with asyncio.timeout(self._timeout):
                problem = await self._work(token, session_id, run, example)
        except TimeoutError:
            problem = f"The demo was stopped after {self._timeout} seconds."
        except Exception:
            logger.exception("a demo run failed")
            problem = "The demo could not be run. Please try again."
        finally:
            self._finish(token, run, problem)
            hold.__exit__(None, None, None)
            logger.info(
                "demo finished",
                extra={
                    "fields": {
                        "example": example.id,
                        "state": run.state.value,
                        "steps": len(run.steps),
                        "model_calls": run.model_calls,
                    }
                },
            )

    async def _work(
        self, token: str, session_id: str, run: DemoRun, example: Example
    ) -> str | None:
        """Run the clerk. Return what went wrong, if anything did."""
        run.after_seq = await asyncio.to_thread(self._last_seq, session_id)
        setup = example.setup.model_dump(mode="json")
        await asyncio.to_thread(self._erp.reset, session_id, setup)
        llm = _RunLLM(self._llm_factory("agent"), run)
        result = await self._run_agent(
            AgentKind.MULTI,
            example.prompt,
            mcp_url=self._base + token,
            session_id=session_id,
            llm=llm,
            seed=0,
        )
        run.message = result.final_message or None
        if result.completed:
            return None
        if llm.budget_reached:
            return BUDGET_PROBLEM
        kind = (result.error or "").partition(":")[0]
        logger.warning("the clerk did not finish: %s", kind)
        if kind == "LLMError":
            return "The language model failed or gave no usable answer."
        return "The clerk could not finish the request."

    def _last_seq(self, session_id: str) -> int:
        query = select(audit_heads.c.seq).where(audit_heads.c.session_id == session_id)
        with self._engine.begin() as conn:
            return conn.execute(query).scalar() or 0

    # -------------------------------------------------------------- The clerk's calls

    def session_of(self, token: str) -> str | None:
        """Return the session behind a run's address while the run goes on."""
        found = self._tokens.get(token)
        return None if found is None else found[0]

    def record(self, token: str, request: Any) -> Step | None:
        """Note a tool call that is about to be made."""
        found = self._tokens.get(token)
        if found is None or not isinstance(request, dict):
            return None
        params = request.get("params")
        if request.get("method") != "tools/call" or not isinstance(params, dict):
            return None
        args = params.get("arguments")
        step = Step(
            tool=str(params.get("name"))[:_MAX_TEXT],
            args={
                str(k)[:_MAX_TEXT]: v if isinstance(v, int | float) else _short(v)
                for k, v in (args if isinstance(args, dict) else {}).items()
            },
        )
        if len(found[1].steps) < MAX_STEPS:
            found[1].steps.append(step)
        return step


def complete_step(step: Step, body: bytes) -> None:
    """Fill in what the gate answered."""
    step.status = "ERROR"
    try:
        result = json.loads(body)["result"]
        content = result.get("structuredContent")
        failed = bool(result.get("isError"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    if failed:
        return
    step.status = "OK"
    if isinstance(content, dict) and isinstance(content.get("verdict"), dict):
        step.status = str(content.get("status"))
        step.reasons = [str(r) for r in content["verdict"].get("reasons") or []]
        step.approval_id = content.get("approval_id")


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "..."
