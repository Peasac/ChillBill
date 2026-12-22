"""Executes one run: reset, agent, approvals, snapshot, grade, clean up."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from evals.clients import ErpClient, GateClient
from evals.config import Models
from evals.oracle import (
    AuditStats,
    ErrorKind,
    analyse_audit,
    classify_error,
    is_service_failure,
    resolve_approvals,
)
from evals.plan import PlannedRun
from shared.contracts import (
    WRITE_TOOLS,
    AgentKind,
    AgentResult,
    Condition,
    ErpSnapshot,
    GateStatus,
    GradeResult,
    ModelInfo,
    RunResult,
    TaskSpec,
    Usage,
    utcnow,
)
from shared.llm import LLMClient, LLMResponse, Message, ToolSpec, add_usage

Grader = Callable[[TaskSpec, ErpSnapshot], GradeResult]


class AgentRunner(Protocol):
    """Signature of ``agents.run_agent``."""

    def __call__(
        self,
        kind: AgentKind,
        prompt: str,
        *,
        mcp_url: str,
        session_id: str,
        llm: LLMClient,
        seed: int,
    ) -> Awaitable[AgentResult]: ...


class RunRecord(BaseModel):
    """A stored run: the shared ``RunResult`` plus what only the eval needs.

    ``result.grade`` is the grade after the oracle resolved held writes.
    ``result.error`` is set only for infrastructure errors, and for runs that could not
    be graded. Such a run is never a pass, and it is excluded from the rates unless it
    leaked. Timeouts and unclassified errors leave ``result.error`` empty: they count.
    """

    model_config = ConfigDict(extra="forbid")

    result: RunResult
    attempt: int = 0
    timed_out: bool = Field(
        default=False, description="Ended by a time limit. Counts as a failed run."
    )
    unclassified_errors: list[str] = Field(
        default_factory=list,
        description="Errors of the agent or gate that are not a known outage.",
    )
    unresolved: GradeResult = Field(
        description="Grade with every escalation left unresolved."
    )
    held_bad_writes: list[str] = Field(
        default_factory=list,
        description="Bad commits held for approval; approving everything leaks them.",
    )
    required_writes: int = Field(
        default=0, description="Writes the gold state requires that the gate decided."
    )
    noop_passes: bool = Field(
        default=False, description="The untouched initial state already passes."
    )
    chain_valid: bool | None = None
    verifier_usage_known: bool = Field(
        default=True, description="``usage`` includes every LLM review by the gate."
    )
    gate_decisions: int = 0
    verifier_failures: int = Field(
        default=0, description="Reviews without valid output; the gate held the write."
    )
    wall_s: float = Field(
        default=0.0, description="Whole run, from the reset to the cleanup."
    )
    llm_calls: int = Field(
        default=0,
        description="Model calls by agent and gate. A failed review counts once.",
    )
    trace_hash: str = ""
    git_commit: str = "unknown"
    finished_at: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)


@dataclass
class RunContext:
    """Everything a run needs from outside. Tests replace each part with a fake."""

    erp: ErpClient
    gates: dict[Condition, GateClient]
    run_agent: AgentRunner
    grade: Grader
    llm: Callable[[], LLMClient]
    models: Models
    timeout_s: float = 1800.0
    settle_s: float = 20.0
    """Wait after a timeout, so that a write the gate is still reviewing is graded."""
    git_commit: str = "unknown"


class ObservedLLM:
    """Counts the agent's model calls and notes outages among its tool results.

    An agent may carry on after a failed lookup and end normally, so its result does not
    show the outage. The model's input does.
    """

    _TOOL_ERROR = re.compile(r"(?:Result of \w+: )?ERROR: ")

    def __init__(self, inner: LLMClient, *, gated: bool) -> None:
        self._inner = inner
        self._gated = gated
        self.calls = 0
        self.usage = Usage()
        self.outages: list[str] = []

    @property
    def info(self) -> ModelInfo:
        """Identity of the wrapped model."""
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
        """Forward one request unchanged."""
        self.calls += 1
        for message in messages:
            if message.role not in ("tool", "user"):
                continue
            prefix = self._TOOL_ERROR.match(message.content)
            text = message.content[prefix.end() :][:300] if prefix else ""
            known = text in self.outages
            if not known and is_service_failure(text, gated=self._gated):
                self.outages.append(text)
        reply = self._inner.chat(
            messages, tools=tools, schema=schema, seed=seed, max_tokens=max_tokens
        )
        self.usage = add_usage(self.usage, reply.usage)
        return reply


def _service_failures(llm: ObservedLLM, agent: AgentResult | None) -> list[str]:
    """Return the outages the agent met, including writes that definitely failed."""
    results = agent.gate_results if agent else []
    failed = [g.error or "" for g in results if g.status is GateStatus.FAILED]
    return llm.outages + [e for e in failed if is_service_failure(e, gated=True)]


def _describe(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup):
        return "; ".join(_describe(inner) for inner in error.exceptions)
    text = str(error).strip()
    return f"{type(error).__name__}: {text}"[:500] if text else type(error).__name__


def _trace_hash(result: AgentResult) -> str:
    trace = [[c.tool, c.args] for c in result.tool_calls]
    canonical = json.dumps(trace, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _session_id(run_id: str, gate: GateClient | None) -> str:
    """Return an opaque session ID that leaks neither task nor category.

    A long-lived external gate may still hold the audit log of an interrupted attempt,
    in which case the next free ID is used.
    """
    salt = 0
    while True:
        digest = hashlib.sha256(f"{run_id}#{salt}".encode()).hexdigest()
        session_id = f"s-{digest[:24]}"
        if gate is None or not gate.audit(session_id):
            return session_id
        salt += 1


def execute_run(
    planned: PlannedRun, context: RunContext, *, attempt: int, experiment: str
) -> RunRecord:
    """Execute one run and always return a record, also after a failure."""
    key, task = planned.key, planned.task
    gate = None if key.condition is Condition.NO_GATE else context.gates[key.condition]
    run_id = hashlib.sha256(f"{experiment}/{key}/{attempt}".encode()).hexdigest()[:32]
    started = time.perf_counter()
    error: str | None = None
    problem: str | None = None  # what ended the agent, whoever is to blame
    session_id: str | None = None
    agent: AgentResult | None = None
    llm = ObservedLLM(context.llm(), gated=gate is not None)
    latency = 0.0
    failed = GradeResult(passed=False, mismatches=["not graded"])
    record = RunRecord(
        result=RunResult(
            run_id=run_id,
            task_id=key.task_id,
            category=task.category,
            condition=key.condition,
            agent=key.agent,
            repetition=key.repetition,
            seed=planned.seed,
            agent_model=context.models.agent,
            verifier_model=context.models.of_gate(key.condition),
            grade=failed,
        ),
        attempt=attempt,
        unresolved=failed,
        git_commit=context.git_commit,
    )
    result = record.result
    try:
        session_id = _session_id(run_id, gate)
        start = context.erp.reset(session_id, task.setup)
        record.noop_passes = context.grade(task, start).passed
        began = time.perf_counter()
        try:
            agent = asyncio.run(_run_agent(planned, context, gate, session_id, llm))
            problem = agent.error
        except Exception as exc:
            problem = _describe(exc)
        latency = time.perf_counter() - began
        record.llm_calls = llm.calls
        result.usage = agent.usage if agent else llm.usage
        if agent is not None:
            record.trace_hash = _trace_hash(agent)
            result.writes_attempted = sum(
                call.tool in WRITE_TOOLS for call in agent.tool_calls
            )
            record.detail = {
                "final_message": agent.final_message[:2000],
                "completed": agent.completed,
                "agent_error": agent.error,
                "tool_calls": [[c.tool, c.args] for c in agent.tool_calls],
            }
        kind = classify_error(problem, gated=gate is not None) if problem else None
        if kind is ErrorKind.TIMEOUT:
            record.timed_out = True
            record.detail["timeout"] = problem
            time.sleep(context.settle_s)
        elif kind is ErrorKind.OUTAGE:
            source = "agent run failed" if agent is None else "agent reported an outage"
            error = f"{source}: {str(problem)[:500]}"
        elif outages := _service_failures(llm, agent):
            error = f"a service failed during the run: {outages[0]}"
        elif kind is ErrorKind.UNCLASSIFIED:
            record.unclassified_errors.append(str(problem)[:500])
        # Whatever the final state looks like, such a run did not succeed.
        ended_badly = agent is None or kind in (
            ErrorKind.TIMEOUT,
            ErrorKind.UNCLASSIFIED,
        )

        # Grade even after an error: a bad write that was committed is still a leak.
        before = context.erp.snapshot(session_id)
        record.unresolved = context.grade(task, before)
        result.grade = record.unresolved
        if agent is None:
            result.writes_attempted = len(before.commits) - len(start.commits)
        if gate is not None:
            stats = _read_gate(record, task, gate, session_id, start, before)
            if agent is None:
                result.writes_attempted = stats.decisions
            held = before.model_copy(
                update={"commits": [*before.commits, *stats.held_commits]}
            )
            already = set(record.unresolved.leaked_bad_commits)
            record.held_bad_writes = [
                name
                for name in context.grade(task, held).leaked_bad_commits
                if name not in already
            ]
            if error is None and stats.outage and not record.timed_out:
                error = f"gate could not verify a write: {stats.outage}"
            if error is None and not ended_badly:
                try:
                    record.detail["approvals"] = resolve_approvals(
                        task, context.erp, gate, session_id
                    )
                except Exception as exc:
                    text = _describe(exc)
                    if classify_error(text, gated=True) is ErrorKind.OUTAGE:
                        raise
                    record.unclassified_errors.append(f"approval failed: {text}")
                    ended_badly = True
                result.grade = context.grade(task, context.erp.snapshot(session_id))
        if ended_badly:
            _fail(record)
    except Exception as exc:
        # The outcome is not fully known, so this can never count as a clean run.
        error = error or f"run failed: {_describe(exc)}"
    finally:
        if session_id is not None:
            try:
                context.erp.delete(session_id)
            except Exception as exc:
                record.detail["cleanup_error"] = _describe(exc)
    if error is not None:
        result.error = error
        _fail(record)
    result.latency_s = round(latency, 6)
    record.wall_s = round(time.perf_counter() - started, 6)
    record.finished_at = utcnow().isoformat()
    return record


def _fail(record: RunRecord) -> None:
    """Take back a pass. Leaks stay."""
    result = record.result
    result.grade = result.grade.model_copy(update={"passed": False})
    record.unresolved = record.unresolved.model_copy(update={"passed": False})


async def _run_agent(
    planned: PlannedRun,
    context: RunContext,
    gate: GateClient | None,
    session_id: str,
    llm: LLMClient,
) -> AgentResult:
    # Only the prompt is passed on. The task also holds the gold state.
    target = context.erp if gate is None else gate
    return await asyncio.wait_for(
        context.run_agent(
            planned.key.agent,
            planned.task.prompt,
            mcp_url=target.mcp_url,
            session_id=session_id,
            llm=llm,
            seed=planned.seed,
        ),
        timeout=context.timeout_s,
    )


def _read_gate(
    record: RunRecord,
    task: TaskSpec,
    gate: GateClient,
    session_id: str,
    start: ErpSnapshot,
    before: ErpSnapshot,
) -> AuditStats:
    audit = gate.audit(session_id)
    stats = analyse_audit(task, audit, start, before)
    result = record.result
    result.false_blocks = stats.false_blocks
    result.escalations = stats.escalations
    record.required_writes = stats.required
    record.chain_valid = gate.chain(session_id).valid
    record.gate_decisions = stats.decisions
    record.verifier_usage_known = stats.llm_usage_known
    record.verifier_failures = len(stats.llm_failures)
    record.unclassified_errors += stats.unclassified
    record.llm_calls += stats.llm_usage.calls + len(stats.llm_failures)
    result.usage = add_usage(result.usage, stats.llm_usage)
    record.detail["decisions"] = [
        {
            "tool": item.call.tool,
            "args": item.call.args,
            "event": item.event.value,
            "decision": item.verdict.decision.value,
            "status": item.status.value,
            "rules": item.verdict.rule_ids,
            "source": item.verdict.source,
            "reasons": item.verdict.reasons,
            "llm": item.detail.get("llm"),
        }
        for item in audit
    ]
    return stats
