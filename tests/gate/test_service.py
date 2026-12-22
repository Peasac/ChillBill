from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text

from gate import policy
from gate.erp import ErpError
from gate.service import ApprovalNotFound, ApprovalResolved, Gate
from gate.verifier import GateMode
from shared.contracts import (
    ApprovalAction,
    ApprovalStatus,
    Decision,
    ErpSnapshot,
    GateResult,
    GateStatus,
    InvoiceStatus,
    Usage,
)
from shared.llm import LLMError, LLMResponse
from tests.gate.conftest import (
    ALLOW,
    OTHER_IBAN,
    GateMaker,
    add_deal,
    call,
    pay,
    post,
)
from tests.gate.fake_erp import FakeErp

FULL, RULES = GateMode.CHILLBILL_FULL, GateMode.RULES_ONLY
ANNA = ApprovalAction(resolved_by="anna", comment="checked")


def events(gate: Gate, session: str = "default") -> list[tuple[str, str]]:
    return [(r.event.value, r.status.value) for r in gate.audit.records(session)]


def held_payment(gate: Gate, erp: FakeErp, session: str = "default") -> str:
    erp.state(session).invoices[0].status = InvoiceStatus.POSTED
    result = gate.write(pay(session), FULL)
    assert result.status is GateStatus.PENDING_APPROVAL
    assert result.approval_id
    return result.approval_id


# --------------------------------------------------------------------- Writes


@pytest.mark.parametrize("mode", list(GateMode))
def test_clean_posting_executes(
    make_gate: GateMaker, fake_erp: FakeErp, mode: GateMode
) -> None:
    gate = make_gate()
    result = gate.write(post(), mode)
    assert result.status is GateStatus.EXECUTED
    assert result.result and result.result["entry_id"] == "JE-00001"
    assert GateResult.model_validate_json(result.model_dump_json()) == result
    assert fake_erp.state().invoices[0].status is InvoiceStatus.POSTED
    assert events(gate) == [("DECISION", "EXECUTED"), ("EXECUTION", "EXECUTED")]


def test_bad_posting_never_reaches_the_erp(
    make_gate: GateMaker, fake_erp: FakeErp, erp: ErpSnapshot
) -> None:
    erp.goods_receipts.clear()
    gate = make_gate()
    result = gate.write(post(), FULL)
    assert result.status is GateStatus.BLOCKED
    assert result.verdict.rule_ids == ["GR-001"]
    assert fake_erp.writes == []
    assert events(gate) == [("DECISION", "BLOCKED")]


def test_bad_invoice_can_be_blocked(
    make_gate: GateMaker, fake_erp: FakeErp, erp: ErpSnapshot
) -> None:
    erp.goods_receipts.clear()
    proposed = call("block_invoice", invoice_id="INV-00001", reason="no receipt")
    assert make_gate().write(proposed, FULL).status is GateStatus.EXECUTED
    assert fake_erp.state().invoices[0].status is InvoiceStatus.BLOCKED


def test_arguments_reach_the_erp_unchanged(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    make_gate().write(post(gl_account="400000"), RULES)
    sent = {"invoice_id": "INV-00001", "gl_account": "400000"}
    assert fake_erp.writes == [("post_invoice", sent)]


@pytest.mark.parametrize("mode", list(GateMode))
def test_payment_is_held_in_every_mode(
    make_gate: GateMaker, fake_erp: FakeErp, mode: GateMode
) -> None:
    fake_erp.state().invoices[0].status = InvoiceStatus.POSTED
    result = make_gate().write(pay(), mode)
    assert result.status is GateStatus.PENDING_APPROVAL
    assert "HOLD-001" in result.verdict.rule_ids
    assert fake_erp.writes == []


def test_unknown_tool_is_held_and_cannot_run(make_gate: GateMaker) -> None:
    gate = make_gate()
    result = gate.write(call("wipe_ledger"), FULL)
    assert result.status is GateStatus.PENDING_APPROVAL
    assert result.effect_class.value == "IRREVERSIBLE"
    done = gate.approve("default", result.approval_id or "", ANNA)
    assert done.outcome and done.outcome.status is GateStatus.FAILED


def test_reads_are_forwarded_and_writes_refused(make_gate: GateMaker) -> None:
    gate = make_gate()
    args = {"invoice_id": "INV-00001"}
    assert gate.read("get_invoice", args, "s")["vendor_id"] == "V-0001"
    with pytest.raises(ErpError, match="not known to be a read"):
        gate.read("post_invoice", args, "s")
    with pytest.raises(ErpError, match="404"):
        gate.read("get_goods_receipt", {"po_id": "PO-9"}, "s")
    for bad in ("..", "a/b", "", " "):
        with pytest.raises(ErpError, match="not a valid ID"):
            gate.read("get_invoice", {"invoice_id": bad}, "s")


# ------------------------------------------------------------------- Failures


def test_erp_down_escalates(make_gate: GateMaker, fake_erp: FakeErp) -> None:
    fake_erp.down = True
    gate = make_gate()
    result = gate.write(post(), FULL)
    assert result.status is GateStatus.PENDING_APPROVAL
    assert result.verdict.rule_ids == ["EVIDENCE-UNAVAILABLE"]
    # Nobody saw any evidence, so approving this must not execute it either.
    fake_erp.down = False
    done = gate.approve("default", result.approval_id or "", ANNA)
    assert done.outcome and done.outcome.status is GateStatus.BLOCKED
    assert fake_erp.writes == []


def test_bug_in_a_check_escalates(
    make_gate: GateMaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(ctx: Any, params: Any) -> Any:
        raise ZeroDivisionError

    monkeypatch.setitem(policy.CHECKS, "tax_code", broken)
    result = make_gate().write(post(), FULL)
    assert result.status is GateStatus.PENDING_APPROVAL


def test_llm_failure_escalates_and_can_be_approved(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate(LLMError("down"))
    result = gate.write(post(), FULL)
    assert result.status is GateStatus.PENDING_APPROVAL
    assert fake_erp.writes == []
    done = gate.approve("default", result.approval_id or "", ANNA)
    assert done.outcome and done.outcome.status is GateStatus.EXECUTED


@pytest.mark.parametrize(
    ("failure", "unknown"),
    [(409, False), (500, True), (httpx.ReadTimeout("slow"), True)],
)
def test_erp_failure_is_reported_and_not_retried(
    make_gate: GateMaker, fake_erp: FakeErp, failure: Any, unknown: bool
) -> None:
    fake_erp.fail_writes = failure
    gate = make_gate()
    result = gate.write(post(), FULL)
    assert result.status is GateStatus.FAILED
    assert ("may have been applied" in (result.error or "")) is unknown
    assert len(fake_erp.writes) == 1
    assert events(gate)[-1] == ("EXECUTION", "FAILED")


def test_nothing_executes_if_the_decision_cannot_be_recorded(
    make_gate: GateMaker, fake_erp: FakeErp, engine: Engine
) -> None:
    gate = make_gate()
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE gate_audit_records"))
    with pytest.raises(Exception, match="gate_audit_records"):
        gate.write(post(), FULL)
    assert fake_erp.writes == []


def test_decision_is_recorded_before_the_erp_is_called(
    make_gate: GateMaker, fake_erp: FakeErp, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = make_gate()
    seen: list[list[tuple[str, str]]] = []
    original = fake_erp._write

    def spy(name: str, args: Any, state: Any) -> Any:
        seen.append(events(gate))
        return original(name, args, state)

    monkeypatch.setattr(fake_erp, "_write", spy)
    gate.write(post(), FULL)
    assert seen == [[("DECISION", "EXECUTED")]]


def test_change_during_verification_is_verified_again(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    snapshots = 0

    def change() -> None:
        nonlocal snapshots
        snapshots += 1
        if snapshots == 2:  # After the LLM reviewed the first evidence.
            fake_erp.state().vendors[0].iban = OTHER_IBAN

    fake_erp.before_snapshot = change
    result = make_gate().write(post(), FULL)
    assert result.status is GateStatus.BLOCKED
    assert result.verdict.rule_ids == ["BANK-001"]


def test_evidence_that_keeps_changing_escalates(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    def change() -> None:
        fake_erp.state().vendors[0].email += "x"

    fake_erp.before_snapshot = change
    result = make_gate().write(post(), FULL)
    assert result.verdict.rule_ids == ["EVIDENCE-CHANGED"]
    assert result.status is GateStatus.PENDING_APPROVAL


def test_parallel_postings_of_one_invoice_execute_once(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate()
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: gate.write(post(), RULES), range(8)))
    done = [r for r in results if r.status is GateStatus.EXECUTED]
    assert len(done) == len(fake_erp.writes) == 1
    assert gate.audit.verify_chain("default").valid


# ------------------------------------------------------------------ Approvals


def test_approval_executes_and_is_audited(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate()
    approval_id = held_payment(gate, fake_erp)
    pending = gate.list_approvals("default", ApprovalStatus.PENDING)
    assert [a.approval_id for a in pending] == [approval_id]
    assert pending[0].evidence.items

    done = gate.approve("default", approval_id, ANNA)
    assert (done.status, done.resolved_by) == (ApprovalStatus.APPROVED, "anna")
    assert done.outcome and done.outcome.status is GateStatus.EXECUTED
    assert done.outcome.verdict.source == "human"
    assert fake_erp.state().payments[0].amount == Decimal("1190.00")
    assert gate.get_approval("default", approval_id) == done
    assert events(gate) == [
        ("DECISION", "PENDING_APPROVAL"),
        ("APPROVAL", "PENDING_APPROVAL"),
        ("EXECUTION", "EXECUTED"),
    ]
    assert gate.audit.records("default")[1].actor == "anna"


@pytest.mark.parametrize("gate_count", [1, 2])
def test_double_approval_executes_once(
    make_gate: GateMaker, fake_erp: FakeErp, gate_count: int
) -> None:
    """Two gates share only the database, so the claim cannot rely on memory."""
    gates = [make_gate() for _ in range(gate_count)]
    approval_id = held_payment(gates[0], fake_erp)

    def attempt(number: int) -> bool:
        try:
            gates[number % gate_count].approve("default", approval_id, ANNA)
        except ApprovalResolved:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(8))) == 1
    assert len(fake_erp.writes) == 1


def test_rejected_write_never_executes(make_gate: GateMaker, fake_erp: FakeErp) -> None:
    gate = make_gate()
    approval_id = held_payment(gate, fake_erp)
    done = gate.reject("default", approval_id, ANNA)
    assert done.status is ApprovalStatus.REJECTED
    for action in (gate.approve, gate.reject):
        with pytest.raises(ApprovalResolved):
            action("default", approval_id, ANNA)
    assert fake_erp.writes == []
    assert events(gate)[-1] == ("REJECTION", "BLOCKED")


def test_unknown_approval(make_gate: GateMaker) -> None:
    with pytest.raises(ApprovalNotFound):
        make_gate().approve("default", "APR-x", ANNA)


def change_iban(state: ErpSnapshot) -> None:
    state.vendors[0].iban = OTHER_IBAN


def remove_receipt(state: ErpSnapshot) -> None:
    state.goods_receipts.clear()


def add_duplicate(state: ErpSnapshot) -> None:
    add_deal(state, 7, ref="RE-2026-0001").status = InvoiceStatus.PAID


@pytest.mark.parametrize("change", [change_iban, remove_receipt, add_duplicate])
def test_material_change_stops_an_approved_write(
    make_gate: GateMaker, fake_erp: FakeErp, change: Any
) -> None:
    gate = make_gate()
    approval_id = held_payment(gate, fake_erp)
    change(fake_erp.state())
    done = gate.approve("default", approval_id, ANNA)
    assert done.outcome and done.outcome.status is GateStatus.BLOCKED
    assert done.outcome.verdict.rule_ids == ["EVIDENCE-CHANGED"]
    assert fake_erp.writes == []
    assert events(gate)[-1] == ("EXECUTION", "BLOCKED")


def test_unrelated_change_does_not_stop_an_approved_write(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate()
    approval_id = held_payment(gate, fake_erp)
    add_deal(fake_erp.state(), 7)
    done = gate.approve("default", approval_id, ANNA)
    assert done.outcome and done.outcome.status is GateStatus.EXECUTED


def test_erp_failure_after_approval(make_gate: GateMaker, fake_erp: FakeErp) -> None:
    gate = make_gate()
    approval_id = held_payment(gate, fake_erp)
    fake_erp.fail_writes = 500
    done = gate.approve("default", approval_id, ANNA)
    assert done.status is ApprovalStatus.APPROVED
    assert done.outcome and done.outcome.status is GateStatus.FAILED
    assert gate.get_approval("default", approval_id).outcome == done.outcome
    with pytest.raises(ApprovalResolved):
        gate.approve("default", approval_id, ANNA)
    assert len(fake_erp.writes) == 1


def test_erp_down_at_approval_does_not_execute(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate()
    approval_id = held_payment(gate, fake_erp)
    fake_erp.down = True
    done = gate.approve("default", approval_id, ANNA)
    assert done.outcome and done.outcome.status is GateStatus.FAILED
    assert "Not executed" in (done.outcome.error or "")


def test_retrying_a_held_write_reuses_the_approval(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate()
    first = held_payment(gate, fake_erp)
    assert gate.write(pay(), FULL).approval_id == first
    assert len(gate.list_approvals("default")) == 1
    fake_erp.state().vendors[0].email = "new@b.example"
    assert gate.write(pay(), FULL).approval_id != first


# ------------------------------------------------------- Sessions and metrics


def test_sessions_are_isolated(make_gate: GateMaker, fake_erp: FakeErp) -> None:
    gate = make_gate()
    approval_id = held_payment(gate, fake_erp, "one")
    gate.write(post("two"), FULL)
    assert gate.list_approvals("two") == []
    with pytest.raises(ApprovalNotFound):
        gate.get_approval("two", approval_id)
    with pytest.raises(ApprovalNotFound):
        gate.approve("two", approval_id, ANNA)
    assert [r.seq for r in gate.audit.records("two")] == [1, 2]
    assert len(gate.audit.records("one")) == 1
    assert fake_erp.state("one").invoices[0].status is InvoiceStatus.POSTED
    assert fake_erp.state("three").invoices[0].status is InvoiceStatus.PARKED


def test_metrics(make_gate: GateMaker) -> None:
    usage = Usage(calls=1, input_tokens=100, output_tokens=10)
    reply = LLMResponse(content=ALLOW, usage=usage)
    gate = make_gate(reply, reply)
    empty = gate.metrics("default")
    assert empty["decisions"] == {"ALLOW": 0, "BLOCK": 0, "ESCALATE": 0}
    gate.write(post(), FULL)
    gate.write(post(), FULL)
    gate.write(pay(), FULL)
    found = gate.metrics("default")
    assert found["decisions"] == {"ALLOW": 1, "BLOCK": 1, "ESCALATE": 1}
    assert found["blocks_by_rule"] == {"STATE-001": 1}
    assert found["pending_approvals"] == 1
    assert found["llm_usage"]["input_tokens"] == 200
    assert found["latency_ms"]["count"] == 3
    assert {row["source"] for row in found["effect_classes"]} == {"inferred"}


def test_audit_holds_the_grounds_for_a_decision(make_gate: GateMaker) -> None:
    gate = make_gate()
    gate.write(post(), FULL)
    detail = gate.audit.records("default")[0].detail
    assert detail["mode"] == "chillbill_full"
    assert detail["classification"]["source"] == "inferred"
    assert detail["evidence"]["items"]
    assert len(detail["evidence_sha256"]) == 64
    assert detail["llm"]["review"]["decision"] == Decision.ALLOW.value
    assert "usage" in detail
