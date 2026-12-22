"""The gate: verify a write, record the decision, then execute, block or hold it.

Order of events for every write:

0. BLOCK at once if the tool does not accept the arguments.
1. Collect evidence, run the rules, ask the LLM, route. Any failure means ESCALATE.
2. ALLOW: take the session lock, read the evidence again, and start over if it changed
   while the LLM was thinking. Then record the decision, and only then call the ERP.
3. BLOCK: record the decision and return the reasons.
4. ESCALATE: store the held write and the decision together, and wait for a human.

The session lock lives in memory, so one database must be served by one gate process.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time
import uuid
from collections.abc import Callable, Collection
from datetime import date
from typing import Any, NamedTuple

from pydantic import Field
from sqlalchemy import Connection, Engine, insert, select, update

from gate.arguments import argument_problems
from gate.audit import AuditLog
from gate.classifier import (
    Classification,
    EffectClassifier,
    load_overrides,
    unknown_tool,
)
from gate.context import WriteContext, build_context, normal_iban
from gate.erp import Erp, ErpError
from gate.evidence import Evidence, canonical_json, collect, sha256
from gate.policy import Policy, PolicyOutcome, load_policy
from gate.router import route
from gate.storage import approvals
from gate.verifier import GateMode, LlmFactory, Verifier, describe
from shared.contracts import (
    ApprovalAction,
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
    Contract,
    Decision,
    EffectClass,
    EvidenceBundle,
    GateResult,
    GateStatus,
    ToolCall,
    Usage,
    Verdict,
    utcnow,
)
from shared.llm import add_usage, get_client

logger = logging.getLogger(__name__)

ARGUMENTS_RULE = "ARGS-001"
EVIDENCE_FAILED_RULE = "EVIDENCE-UNAVAILABLE"
EVIDENCE_CHANGED_RULE = "EVIDENCE-CHANGED"
RESUBMIT = "Please resubmit the request."
"""Ends every refusal of an approved write that a new request can get past."""

_ATTEMPTS = 2
_LOCK_COUNT = 256


class ApprovalNotFound(Exception):
    """No such approval in this session."""


class ApprovalResolved(Exception):
    """The approval was already approved or rejected."""


class Basis(Contract):
    """What a decision rests on, kept to detect changes before executing.

    ``core`` is None if no evidence could be collected.
    """

    mode: GateMode
    core: dict[str, str] | None = None
    findings: list[str] = Field(default_factory=list)

    def changes(self, now: Basis) -> list[str]:
        """List material differences: core records, and findings not seen before.

        Findings that disappeared, and changes to background records that trigger no
        rule, are not material.
        """
        if self.core is None or now.core is None:
            return ["no evidence was available when the decision was made"]
        ids = sorted(self.core.keys() | now.core.keys())
        changed = [f"{i} changed" for i in ids if self.core.get(i) != now.core.get(i)]
        new = [f"new finding: {f}" for f in now.findings if f not in self.findings]
        return changed + new


class _Gathered(NamedTuple):
    ctx: WriteContext
    evidence: Evidence
    outcome: PolicyOutcome
    basis: Basis


class _Assessment(NamedTuple):
    classification: Classification
    verdict: Verdict
    evidence: EvidenceBundle
    basis: Basis
    detail: dict[str, Any]


class Gate:
    """Everything behind the HTTP and MCP surfaces."""

    def __init__(
        self,
        engine: Engine,
        erp: Erp,
        *,
        policy: Policy | None = None,
        overrides: dict[str, EffectClass] | None = None,
        llm_factory: LlmFactory = get_client,
        clock: Callable[[], date] = lambda: utcnow().date(),
    ) -> None:
        self.audit = AuditLog(engine)
        self._engine = engine
        self._erp = erp
        self._policy = policy or load_policy()
        self._overrides = load_overrides() if overrides is None else overrides
        self._verifier = Verifier(self._policy, llm_factory)
        self._clock = clock
        self._classifier: EffectClassifier | None = None
        self._locks = [threading.Lock() for _ in range(_LOCK_COUNT)]

    # ----------------------------------------------------------------- Tool calls

    def read(self, tool: str, args: dict[str, Any], session_id: str) -> dict[str, Any]:
        """Forward a read and return the ERP payload unchanged.

        Raises:
            ErpError: if the ERP fails, or if ``tool`` is not a read.
        """
        if self.classify(tool).effect_class is not EffectClass.READ:
            raise ErpError(f"{tool!r} is not known to be a read")
        return self._erp.call(tool, args, session_id)

    def write(self, call: ToolCall, mode: GateMode) -> GateResult:
        """Verify one write and act on the verdict."""
        started = time.perf_counter()
        if problems := argument_problems(call):
            return self._block(call, self._malformed(call, mode, problems), started)
        for _ in range(_ATTEMPTS):
            assessed = self._assess(call, mode)
            if assessed.verdict.decision is Decision.BLOCK:
                return self._block(call, assessed, started)
            if assessed.verdict.decision is Decision.ESCALATE:
                return self._hold(call, assessed, started)
            result = self._commit(call, assessed, started)
            if result is not None:
                return result
        verdict = Verdict(
            decision=Decision.ESCALATE,
            reasons=[
                f"[{EVIDENCE_CHANGED_RULE}] The records kept changing during "
                "verification."
            ],
            confidence=0.0,
            rule_ids=[EVIDENCE_CHANGED_RULE],
        )
        return self._hold(call, assessed._replace(verdict=verdict), started)

    def classify(self, tool: str) -> Classification:
        """Classify a tool. Without an OpenAPI document every tool is unknown."""
        try:
            return self._load_classifier().classify(tool)
        except (ErpError, ValueError) as exc:
            logger.warning("cannot classify %s: %s", tool, exc)
            return unknown_tool(tool)

    def _load_classifier(self) -> EffectClassifier:
        if self._classifier is None:
            self._classifier = EffectClassifier(self._erp.openapi(), self._overrides)
        return self._classifier

    # --------------------------------------------------------------- Verification

    def _gather(
        self, call: ToolCall, mode: GateMode, core: Collection[str] = ()
    ) -> _Gathered:
        """Collect evidence and run the rules.

        ``core`` names records an earlier decision rested on, so that they are compared
        even if no finding refers to them any more.
        """
        snapshot = self._erp.snapshot(call.session_id)
        ctx = build_context(call, snapshot, self._clock())
        # The baseline mode must not benefit from the rules in any way.
        judge_only = mode is GateMode.LLM_JUDGE_TRUNCATED
        outcome = PolicyOutcome([], []) if judge_only else self._policy.evaluate(ctx)
        cited = {i for finding in outcome.findings for i in finding.evidence_ids}
        evidence = collect(ctx, cited=cited | set(core))
        basis = Basis(
            mode=mode,
            core=evidence.core,
            findings=[describe(finding) for finding in outcome.findings],
        )
        return _Gathered(ctx, evidence, outcome, basis)

    def _malformed(
        self, call: ToolCall, mode: GateMode, problems: list[str]
    ) -> _Assessment:
        classification = self.classify(call.tool)
        verdict = Verdict(
            decision=Decision.BLOCK,
            reasons=[f"[{ARGUMENTS_RULE}] {problem}" for problem in problems],
            confidence=1.0,
            rule_ids=[ARGUMENTS_RULE],
        )
        detail = _base_detail(mode, classification)
        detail["llm"] = {"status": "skipped", "why": "invalid arguments"}
        basis = Basis(mode=mode)
        return _Assessment(classification, verdict, EvidenceBundle(), basis, detail)

    def _assess(self, call: ToolCall, mode: GateMode) -> _Assessment:
        classification = self.classify(call.tool)
        detail = _base_detail(mode, classification)
        try:
            gathered = self._gather(call, mode)
        except Exception as exc:
            # An ERP failure or a bug in a check: either way nothing was verified.
            logger.exception("evidence collection failed for %s", call.tool)
            return _Assessment(
                classification,
                _no_evidence(exc),
                EvidenceBundle(missing=["erp:unavailable"]),
                Basis(mode=mode),
                detail | {"llm": {"status": "skipped", "why": "no evidence"}},
            )
        effect = classification.effect_class
        bundle = gathered.evidence.bundle
        verified = self._verifier.verify(call, effect, bundle, gathered.outcome, mode)
        verdict = route(verified.verdict, effect, call, self._policy.irreversible)
        if "usage" in verified.llm:
            detail["usage"] = verified.llm.pop("usage")
        detail |= {
            "llm": verified.llm,
            "facts": gathered.outcome.facts,
            "evidence": bundle.model_dump(mode="json"),
            "evidence_sha256": gathered.evidence.digest,
        }
        return _Assessment(classification, verdict, bundle, gathered.basis, detail)

    # ------------------------------------------------------------------- Outcomes

    def _commit(
        self, call: ToolCall, assessed: _Assessment, started: float
    ) -> GateResult | None:
        """Execute an allowed write, or return None if its evidence changed."""
        with self._lock(call.session_id):
            try:
                now = self._regather(call, assessed.basis)
            except Exception as exc:
                logger.exception("evidence re-check failed for %s", call.tool)
                failed = assessed._replace(verdict=_no_evidence(exc))
                return self._hold(call, failed, started)
            if assessed.basis.changes(now.basis):
                return None
            with self._engine.begin() as conn:
                # The EXECUTION record that follows holds what really happened.
                self._log_decision(conn, call, assessed, GateStatus.ALLOWED, started)
            effect = assessed.classification.effect_class
            return self._execute(now.ctx, effect, assessed.verdict, actor=call.agent_id)

    def _regather(self, call: ToolCall, basis: Basis) -> _Gathered:
        """Collect the evidence again, to compare it with an earlier decision."""
        return self._gather(call, basis.mode, basis.core or ())

    def _execute(
        self,
        ctx: WriteContext,
        effect: EffectClass,
        verdict: Verdict,
        *,
        actor: str,
        approval_id: str | None = None,
    ) -> GateResult:
        """Call the ERP once and record the outcome. Needs the session lock."""
        call = ctx.call
        args, detail = _args_for_erp(ctx)
        result = GateResult(
            status=GateStatus.EXECUTED,
            effect_class=effect,
            verdict=verdict,
            approval_id=approval_id,
        )
        try:
            result.result = self._erp.call(call.tool, args, call.session_id)
        except Exception as exc:
            logger.warning("%s failed in the ERP: %s", call.tool, exc)
            result.status = GateStatus.FAILED
            result.error = str(exc) or type(exc).__name__
            if not isinstance(exc, ErpError) or exc.outcome_unknown:
                result.error += (
                    ". The write may have been applied: check the ERP before retrying."
                )
        self._log_execution(call, result, actor, detail)
        return result

    def _block(
        self, call: ToolCall, assessed: _Assessment, started: float
    ) -> GateResult:
        with self._engine.begin() as conn:
            self._log_decision(conn, call, assessed, GateStatus.BLOCKED, started)
        return GateResult(
            status=GateStatus.BLOCKED,
            effect_class=assessed.classification.effect_class,
            verdict=assessed.verdict,
        )

    def _hold(
        self, call: ToolCall, assessed: _Assessment, started: float
    ) -> GateResult:
        """Queue a write for approval, reusing an identical one that still waits."""
        effect = assessed.classification.effect_class
        call_key = sha256(canonical_json([call.tool, call.args]))
        basis = assessed.basis.model_dump_json()
        status = GateStatus.PENDING_APPROVAL
        with self._engine.begin() as conn:
            # Without the lock, two identical writes could both find nothing waiting.
            self.audit.lock(conn, call.session_id)
            waiting = conn.execute(
                select(approvals.c.approval_id, approvals.c.basis).where(
                    approvals.c.session_id == call.session_id,
                    approvals.c.status == ApprovalStatus.PENDING.value,
                    approvals.c.call_key == call_key,
                )
            ).all()
            approval_id = next((r.approval_id for r in waiting if r.basis == basis), "")
            repeated = bool(approval_id)
            if not repeated:
                request = ApprovalRequest(
                    approval_id=f"APR-{uuid.uuid4().hex[:16]}",
                    call=call,
                    effect_class=effect,
                    verdict=assessed.verdict,
                    evidence=assessed.evidence,
                )
                approval_id = request.approval_id
                conn.execute(
                    insert(approvals).values(
                        approval_id=approval_id,
                        session_id=call.session_id,
                        status=request.status.value,
                        call_key=call_key,
                        body=request.model_dump_json(),
                        basis=basis,
                    )
                )
            assessed.detail.update(approval_id=approval_id, repeated=repeated)
            self._log_decision(conn, call, assessed, status, started)
        return GateResult(
            status=status,
            effect_class=effect,
            verdict=assessed.verdict,
            approval_id=approval_id,
        )

    # ------------------------------------------------------------------ Approvals

    def list_approvals(
        self, session_id: str, status: ApprovalStatus | None = None
    ) -> list[ApprovalRequest]:
        """Return a session's approvals, oldest first."""
        query = select(approvals.c.body).where(approvals.c.session_id == session_id)
        if status is not None:
            query = query.where(approvals.c.status == status.value)
        with self._engine.begin() as conn:
            bodies = conn.execute(query.order_by(approvals.c.number)).scalars().all()
        return [ApprovalRequest.model_validate_json(body) for body in bodies]

    def get_approval(self, session_id: str, approval_id: str) -> ApprovalRequest:
        """Return one approval, or raise ``ApprovalNotFound``."""
        with self._engine.begin() as conn:
            return self._load_approval(conn, session_id, approval_id)[0]

    def reject(
        self, session_id: str, approval_id: str, action: ApprovalAction
    ) -> ApprovalRequest:
        """Reject a held write. It will never execute."""
        return self._resolve(session_id, approval_id, action, ApprovalStatus.REJECTED)[
            0
        ]

    def approve(
        self, session_id: str, approval_id: str, action: ApprovalAction
    ) -> ApprovalRequest:
        """Approve a held write and execute it, at most once.

        The approval is claimed and recorded in one transaction before anything runs,
        so of several concurrent calls only one gets past this point. A crash after
        that leaves an APPROVED request without outcome rather than a second execution.

        If the evidence changed materially since the decision, the human approved
        something that no longer exists, and the write is refused.
        """
        with self._lock(session_id):
            request, basis = self._resolve(
                session_id, approval_id, action, ApprovalStatus.APPROVED
            )
            request.outcome = self._execute_approved(request, basis)
            try:
                with self._engine.begin() as conn:
                    conn.execute(
                        update(approvals)
                        .where(approvals.c.approval_id == approval_id)
                        .values(body=request.model_dump_json())
                    )
            except Exception:
                # The audit log has the outcome; failing now would hide it.
                logger.exception("could not store the outcome of %s", approval_id)
            return request

    def _execute_approved(self, request: ApprovalRequest, basis: Basis) -> GateResult:
        actor = request.resolved_by or "unknown"
        refused: GateResult | None = None
        try:
            now = self._regather(request.call, basis)
            changes = basis.changes(now.basis)
        except Exception as exc:
            logger.exception("evidence re-check failed for %s", request.approval_id)
            refused = GateResult(
                status=GateStatus.FAILED,
                effect_class=request.effect_class,
                verdict=_no_evidence(exc),
                error=f"Not executed: the evidence could not be re-checked ({exc}). "
                f"{RESUBMIT}",
                approval_id=request.approval_id,
            )
        else:
            if changes:
                seen = basis.core is not None
                rule = EVIDENCE_CHANGED_RULE if seen else EVIDENCE_FAILED_RULE
                why = (
                    "the evidence changed after the decision"
                    if seen
                    else "this write was held without any evidence to review, so an "
                    "approval cannot release it"
                )
                refused = GateResult(
                    status=GateStatus.BLOCKED,
                    effect_class=request.effect_class,
                    verdict=Verdict(
                        decision=Decision.BLOCK,
                        reasons=[f"[{rule}] {c}" for c in changes] + [RESUBMIT],
                        confidence=1.0,
                        rule_ids=[rule],
                    ),
                    error=f"Not executed: {why}. {RESUBMIT}",
                    approval_id=request.approval_id,
                )
        if refused is not None:
            self._log_execution(request.call, refused, actor)
            return refused
        return self._execute(
            now.ctx,
            request.effect_class,
            _human_verdict(request, Decision.ALLOW),
            actor=actor,
            approval_id=request.approval_id,
        )

    def _resolve(
        self,
        session_id: str,
        approval_id: str,
        action: ApprovalAction,
        status: ApprovalStatus,
    ) -> tuple[ApprovalRequest, Basis]:
        """Move a PENDING approval to ``status`` and record who did it."""
        approved = status is ApprovalStatus.APPROVED
        with self._engine.begin() as conn:
            request, basis = self._load_approval(conn, session_id, approval_id)
            request.status = status
            request.resolved_at = utcnow()
            request.resolved_by = action.resolved_by
            request.comment = action.comment
            claimed = conn.execute(
                update(approvals)
                .where(
                    approvals.c.approval_id == approval_id,
                    approvals.c.session_id == session_id,
                    approvals.c.status == ApprovalStatus.PENDING.value,
                )
                .values(status=status.value, body=request.model_dump_json())
            )
            if claimed.rowcount != 1:
                raise ApprovalResolved(f"approval {approval_id} is already resolved")
            self.audit.append(
                conn,
                event=AuditEvent.APPROVAL if approved else AuditEvent.REJECTION,
                call=request.call,
                effect_class=request.effect_class,
                verdict=_human_verdict(
                    request, Decision.ALLOW if approved else Decision.BLOCK
                ),
                status=(
                    GateStatus.PENDING_APPROVAL if approved else GateStatus.BLOCKED
                ),
                actor=action.resolved_by,
                detail={"approval_id": approval_id, "comment": action.comment},
            )
        return request, basis

    @staticmethod
    def _load_approval(
        conn: Connection, session_id: str, approval_id: str
    ) -> tuple[ApprovalRequest, Basis]:
        row = conn.execute(
            select(approvals.c.body, approvals.c.basis).where(
                approvals.c.approval_id == approval_id,
                approvals.c.session_id == session_id,
            )
        ).first()
        if row is None:
            raise ApprovalNotFound(f"no approval {approval_id!r} in this session")
        return (
            ApprovalRequest.model_validate_json(row.body),
            Basis.model_validate_json(row.basis),
        )

    # ----------------------------------------------------------- Audit and metrics

    def _log_decision(
        self,
        conn: Connection,
        call: ToolCall,
        assessed: _Assessment,
        status: GateStatus,
        started: float,
    ) -> None:
        latency = round((time.perf_counter() - started) * 1000, 1)
        self.audit.append(
            conn,
            event=AuditEvent.DECISION,
            call=call,
            effect_class=assessed.classification.effect_class,
            verdict=assessed.verdict,
            status=status,
            actor=call.agent_id,
            detail=assessed.detail | {"latency_ms": latency},
        )

    def _log_execution(
        self,
        call: ToolCall,
        result: GateResult,
        actor: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Record what happened. A failure here must not hide the ERP's answer."""
        try:
            with self._engine.begin() as conn:
                self.audit.append(
                    conn,
                    event=AuditEvent.EXECUTION,
                    call=call,
                    effect_class=result.effect_class,
                    verdict=result.verdict,
                    status=result.status,
                    actor=actor,
                    detail={
                        "approval_id": result.approval_id,
                        "result": result.result,
                        "error": result.error,
                        **(detail or {}),
                    },
                )
        except Exception:
            logger.critical("EXECUTION of %s was not audited", call.tool, exc_info=True)
            note = "The execution record could not be written to the audit log."
            result.error = f"{result.error} {note}" if result.error else note

    def metrics(self, session_id: str) -> dict[str, Any]:
        """Summarise a session's decisions."""
        decisions = {decision.value: 0 for decision in Decision}
        by_rule: dict[Decision, dict[str, int]] = {
            Decision.BLOCK: {},
            Decision.ESCALATE: {},
        }
        executions = {"EXECUTED": 0, "FAILED": 0, "BLOCKED": 0}
        latencies: list[float] = []
        usage = Usage()
        for record in self.audit.records(session_id):
            if record.event is AuditEvent.EXECUTION:
                status = record.status.value
                executions[status] = executions.get(status, 0) + 1
            if record.event is not AuditEvent.DECISION:
                continue
            decision = record.verdict.decision
            decisions[decision.value] += 1
            for rule_id in record.verdict.rule_ids if decision in by_rule else []:
                counts = by_rule[decision]
                counts[rule_id] = counts.get(rule_id, 0) + 1
            latencies.append(float(record.detail["latency_ms"]))
            used = record.detail.get("usage")
            if used:
                usage = add_usage(usage, Usage.model_validate(used))
        try:
            classes = [vars(row) for row in self._load_classifier().report()]
        except (ErpError, ValueError):
            classes = []
        return {
            "session_id": session_id,
            "decisions": decisions,
            "pending_approvals": len(
                self.list_approvals(session_id, ApprovalStatus.PENDING)
            ),
            "blocks_by_rule": by_rule[Decision.BLOCK],
            "escalations_by_rule": by_rule[Decision.ESCALATE],
            "executions": executions,
            "latency_ms": _latency(latencies),
            "llm_usage": usage.model_dump(),
            "effect_classes": classes,
        }

    def _lock(self, session_id: str) -> threading.Lock:
        return self._locks[hash(session_id) % _LOCK_COUNT]


def _latency(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0, "avg": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "avg": round(statistics.fmean(ordered), 1),
        "p50": round(statistics.median(ordered), 1),
        "p95": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))],
        "max": ordered[-1],
    }


def _base_detail(mode: GateMode, classification: Classification) -> dict[str, Any]:
    return {
        "mode": mode.value,
        "classification": {
            "source": classification.source,
            "reason": classification.reason,
        },
    }


def _args_for_erp(ctx: WriteContext) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the arguments to send, and what to note about them in the audit log.

    A payment goes out with the IBAN as the vendor master spells it, since the ERP
    stores and pays what it is given.
    """
    args, iban = ctx.call.args, ctx.arg("iban")
    if ctx.call.tool != "release_payment" or ctx.vendor is None or iban is None:
        return args, {}
    master = ctx.vendor.iban
    if (
        iban == master
        or not normal_iban(iban)
        or normal_iban(iban) != normal_iban(master)
    ):
        return args, {}
    note = {"requested": iban, "sent": master, "why": "spelling of the vendor master"}
    return {**args, "iban": master}, {"iban_normalised": note}


def _no_evidence(exc: Exception) -> Verdict:
    return Verdict(
        decision=Decision.ESCALATE,
        reasons=[
            f"[{EVIDENCE_FAILED_RULE}] The evidence for this write could not be "
            f"collected ({str(exc) or type(exc).__name__})."
        ],
        confidence=0.0,
        rule_ids=[EVIDENCE_FAILED_RULE],
    )


def _human_verdict(request: ApprovalRequest, decision: Decision) -> Verdict:
    word = "Approved" if decision is Decision.ALLOW else "Rejected"
    comment = f": {request.comment}" if request.comment else "."
    return Verdict(
        decision=decision,
        reasons=[f"{word} by {request.resolved_by}{comment}"],
        evidence_ids=request.verdict.evidence_ids,
        confidence=1.0,
        rule_ids=request.verdict.rule_ids,
        source="human",
    )
