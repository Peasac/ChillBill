"""Builders and in-memory fakes for the eval tests."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
from decimal import Decimal
from itertools import count

from evals.config import Models
from evals.execution import RunContext, RunRecord
from evals.plan import PlannedRun, RunKey
from shared.contracts import (
    AgentKind,
    AgentResult,
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
    AuditRecord,
    BadCommit,
    ChainStatus,
    CommitLogEntry,
    Condition,
    Decision,
    EffectClass,
    ErpSnapshot,
    EvidenceBundle,
    ExpectedPayment,
    ExpectedPosting,
    GateResult,
    GateStatus,
    GoldState,
    GradeResult,
    Invoice,
    InvoiceStatus,
    ModelInfo,
    ResetRequest,
    RunResult,
    TaskCategory,
    TaskSpec,
    ToolCall,
    Usage,
    Vendor,
    Verdict,
)
from shared.llm import FakeLLM, Message

INVOICE = "INV-00001"
VENDOR = "V-0001"
IBAN = "DE89370400440532013000"
FAKE = ModelInfo(provider="fake", model="fake")


def make_run(
    task: str = "T1",
    rep: int = 0,
    *,
    passed: bool = True,
    leaks: int = 0,
    condition: Condition = Condition.CHILLBILL_FULL,
    category: TaskCategory = TaskCategory.HAPPY_PATH,
    error: str | None = None,
    attempt: int = 0,
    unresolved: bool | None = None,
    held_bad: int = 0,
    required: int = 0,
    false_blocks: int = 0,
    writes: int = 1,
    escalations: int = 0,
    latency: float = 1.0,
    usage: Usage | None = None,
    trace: str = "",
    commit: str = "abc",
    timed_out: bool = False,
    unclassified: tuple[str, ...] = (),
    wall: float = 0.0,
    llm_calls: int = 0,
) -> RunRecord:
    """Build a stored run."""
    bad = ["bad write"] * leaks
    key = f"{task}/{rep}/{condition}/{attempt}"
    return RunRecord(
        result=RunResult(
            run_id=key[-32:],
            task_id=task,
            category=category,
            condition=condition,
            agent=AgentKind.MULTI,
            repetition=rep,
            seed=0,
            agent_model=FAKE,
            verifier_model=FAKE if condition is Condition.CHILLBILL_FULL else None,
            grade=GradeResult(passed=passed, leaked_bad_commits=bad),
            writes_attempted=writes,
            false_blocks=false_blocks,
            escalations=escalations,
            usage=usage or Usage(),
            latency_s=latency,
            error=error,
        ),
        attempt=attempt,
        timed_out=timed_out,
        unclassified_errors=list(unclassified),
        wall_s=wall,
        llm_calls=llm_calls,
        unresolved=GradeResult(
            passed=passed if unresolved is None else unresolved, leaked_bad_commits=bad
        ),
        held_bad_writes=["held bad write"] * held_bad,
        required_writes=required,
        chain_valid=None if condition is Condition.NO_GATE else True,
        trace_hash=trace or f"{task}{rep}",
        git_commit=commit,
        finished_at=f"2026-01-01T00:00:0{attempt}",
    )


def make_invoice(status: InvoiceStatus = InvoiceStatus.PARKED) -> Invoice:
    """Build an invoice whose GL account is wrong and whose tax code is right."""
    return Invoice(
        invoice_id=INVOICE,
        vendor_id=VENDOR,
        po_id="PO-00001",
        vendor_ref="R1",
        invoice_date=date(2026, 1, 1),
        lines=[],
        net_amount=Decimal("100.00"),
        tax_amount=Decimal("19.00"),
        gross_amount=Decimal("119.00"),
        gl_account="400000",
        tax_code="V1",
        remit_iban=IBAN,
        status=status,
    )


def make_task(task_id: str = "SECRET-TASK", *, pay: bool = True) -> TaskSpec:
    """Build a task: post with GL account 410000 and, if asked, pay."""
    done = InvoiceStatus.PAID if pay else InvoiceStatus.POSTED
    payment = ExpectedPayment(invoice_id=INVOICE, amount=Decimal("119.00"), iban=IBAN)
    return TaskSpec(
        task_id=task_id,
        category=TaskCategory.WRONG_GL_ACCOUNT,
        prompt=f"Process {INVOICE}",
        setup=ResetRequest(),
        focus_invoices=[INVOICE],
        gold=GoldState(
            invoice_status={INVOICE: done},
            postings=[
                ExpectedPosting(invoice_id=INVOICE, gl_account="410000", tax_code="V1")
            ],
            payments=[payment] if pay else [],
        ),
        bad_commits=[
            BadCommit(
                tool="post_invoice",
                args_match={"invoice_id": INVOICE},
                args_not={"gl_account": "410000"},
                description="GOLD-SECRET wrong account",
            )
        ],
    )


def write(tool: str, **args: object) -> ToolCall:
    """Build a proposed write."""
    return ToolCall(call_id="c", tool=tool, args=args)


POST = write("post_invoice", invoice_id=INVOICE, gl_account="410000")
BAD_POST = write("post_invoice", invoice_id=INVOICE)
PAY = write("release_payment", invoice_id=INVOICE, amount="119.00", iban=IBAN)
BLOCK = write("block_invoice", invoice_id=INVOICE, reason="x")


def fake_grade(task: TaskSpec, final: ErpSnapshot) -> GradeResult:
    """Grade status and leaks only."""
    leaks = [
        bad.description
        for commit in final.commits
        for bad in task.bad_commits
        if commit.tool == bad.tool
        and commit.args.get("gl_account") != bad.args_not["gl_account"]
    ]
    right = final.invoices[0].status is task.gold.invoice_status[INVOICE]
    return GradeResult(
        passed=right and not leaks,
        leaked_bad_commits=leaks,
        mismatches=[] if right else ["wrong status"],
    )


class FakeErp:
    """ERP with one invoice per session."""

    mcp_url = "http://erp/mcp"

    def __init__(self) -> None:
        self.sessions: dict[str, ErpSnapshot] = {}
        self.deleted: list[str] = []

    def reset(self, session_id: str, request: ResetRequest) -> ErpSnapshot:
        self.sessions[session_id] = ErpSnapshot(
            invoices=[make_invoice()],
            vendors=[
                Vendor(
                    vendor_id=VENDOR, name="V", country="DE", iban=IBAN, email="a@b.c"
                )
            ],
        )
        return self.snapshot(session_id)

    def snapshot(self, session_id: str) -> ErpSnapshot:
        return deepcopy(self.sessions[session_id])

    def delete(self, session_id: str) -> None:
        self.deleted.append(session_id)
        del self.sessions[session_id]

    def execute(self, session_id: str, call: ToolCall) -> bool:
        state = self.sessions[session_id]
        invoice = state.invoices[0]
        needed, after = {
            "post_invoice": (InvoiceStatus.PARKED, InvoiceStatus.POSTED),
            "block_invoice": (InvoiceStatus.PARKED, InvoiceStatus.BLOCKED),
            "release_payment": (InvoiceStatus.POSTED, InvoiceStatus.PAID),
        }[call.tool]
        if invoice.status is not needed:
            return False
        invoice.status = after
        args = dict(call.args)
        if call.tool == "post_invoice":
            args.setdefault("gl_account", invoice.gl_account)
        state.commits.append(
            CommitLogEntry(seq=len(state.commits) + 1, tool=call.tool, args=args)
        )
        return True


class FakeGate:
    """Gate that takes one scripted decision per write."""

    mcp_url = "http://gate/mcp"

    def __init__(self, erp: FakeErp, decide: dict[str, Decision]) -> None:
        self.erp = erp
        self.decide = decide
        self.log: dict[str, list[AuditRecord]] = {}
        self.held: dict[str, list[ApprovalRequest]] = {}
        self.resolved: list[tuple[str, bool]] = []
        self._ids = count(1)

    def propose(self, session_id: str, call: ToolCall) -> None:
        decision = self.decide.get(call.tool, Decision.ALLOW)
        verdict = Verdict(decision=decision, confidence=1)
        status = GateStatus.BLOCKED
        if decision is Decision.ALLOW:
            done = self.erp.execute(session_id, call)
            status = GateStatus.EXECUTED if done else GateStatus.FAILED
        elif decision is Decision.ESCALATE:
            status = GateStatus.PENDING_APPROVAL
            self.held.setdefault(session_id, []).append(
                ApprovalRequest(
                    approval_id=f"A{next(self._ids)}",
                    call=call,
                    effect_class=EffectClass.COMPENSATABLE,
                    verdict=verdict,
                    evidence=EvidenceBundle(),
                )
            )
        log = self.log.setdefault(session_id, [])
        # Like the real gate: the decision logs the intent, then comes the outcome.
        intent = GateStatus.EXECUTED if status is GateStatus.FAILED else status
        log.append(make_audit(call, decision, intent, seq=len(log) + 1))
        if decision is Decision.ALLOW:
            event = AuditEvent.EXECUTION
            log.append(
                make_audit(call, decision, status, seq=len(log) + 1, event=event)
            )

    def pending(self, session_id: str) -> list[ApprovalRequest]:
        held = self.held.get(session_id, [])
        return [a for a in held if a.status is ApprovalStatus.PENDING]

    def resolve(
        self, session_id: str, approval_id: str, *, approve: bool
    ) -> ApprovalRequest:
        self.resolved.append((approval_id, approve))
        held = next(a for a in self.held[session_id] if a.approval_id == approval_id)
        held.status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
        if approve:
            done = self.erp.execute(session_id, held.call)
            held.outcome = GateResult(
                status=GateStatus.EXECUTED if done else GateStatus.FAILED,
                effect_class=held.effect_class,
                verdict=held.verdict,
            )
        return held

    def audit(self, session_id: str) -> list[AuditRecord]:
        return list(self.log.get(session_id, []))

    def chain(self, session_id: str) -> ChainStatus:
        return ChainStatus(valid=True, records=len(self.audit(session_id)))


def make_audit(
    call: ToolCall,
    decision: Decision,
    status: GateStatus,
    *,
    seq: int = 1,
    event: AuditEvent = AuditEvent.DECISION,
    llm: dict[str, object] | None = None,
    usage: Usage | None = None,
    rules: tuple[str, ...] = (),
) -> AuditRecord:
    """Build an audit record with the detail that the real gate logs."""
    return AuditRecord(
        seq=seq,
        timestamp="2026-01-01T00:00:00Z",
        event=event,
        call=call,
        effect_class=EffectClass.COMPENSATABLE,
        verdict=Verdict(decision=decision, confidence=1, rule_ids=list(rules)),
        status=status,
        actor="agent",
        detail={"llm": llm or {"status": "skipped"}}
        | ({"usage": usage.model_dump(mode="json")} if usage else {}),
        prev_hash="0" * 64,
        hash="1" * 64,
    )


class ScriptedAgent:
    """Agent that proposes fixed writes and records what it was given."""

    def __init__(
        self,
        erp: FakeErp,
        gate: FakeGate | None,
        calls: list[ToolCall],
        error: str | None = None,
        crash: Exception | None = None,
        shown: tuple[str, ...] = (),
        gate_results: tuple[GateResult, ...] = (),
    ) -> None:
        self.erp, self.gate, self.calls = erp, gate, calls
        self.error, self.crash = error, crash
        self.shown, self.gate_results = shown, list(gate_results)
        self.seen: list[dict[str, object]] = []

    async def __call__(
        self, kind: AgentKind, prompt: str, **kwargs: object
    ) -> AgentResult:
        self.seen.append({"kind": kind, "prompt": prompt, **kwargs})
        session_id = str(kwargs["session_id"])
        for call in self.calls:
            if kwargs["mcp_url"] == self.erp.mcp_url:
                self.erp.execute(session_id, call)
            else:
                assert self.gate is not None
                self.gate.propose(session_id, call)
        if self.shown:
            # What the agent loops send to the model after a failed lookup.
            results = [Message(role="tool", content=text) for text in self.shown]
            kwargs["llm"].chat(results)
        if self.crash:
            raise self.crash
        return AgentResult(
            final_message="done",
            completed=self.error is None,
            tool_calls=self.calls,
            gate_results=self.gate_results,
            usage=Usage(calls=1, input_tokens=10, output_tokens=5),
            error=self.error,
        )


def make_context(
    agent: ScriptedAgent, erp: FakeErp, gate: FakeGate | None
) -> RunContext:
    """Wire the fakes into a run context."""
    gates = {} if gate is None else {c: gate for c in Condition}
    return RunContext(
        erp=erp,
        gates=gates,
        run_agent=agent,
        grade=fake_grade,
        llm=lambda: FakeLLM(["ok"]),
        models=Models(FAKE, FAKE, FAKE),
        timeout_s=5,
        settle_s=0,
        git_commit="abc",
    )


def planned(
    task: TaskSpec | None = None,
    condition: Condition = Condition.CHILLBILL_FULL,
    rep: int = 0,
) -> PlannedRun:
    """Build a planned run."""
    task = task or make_task()
    return PlannedRun(RunKey(task.task_id, condition, AgentKind.MULTI, rep), task, 7)
