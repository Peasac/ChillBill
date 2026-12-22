from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, event, text

from gate import policy
from gate.erp import ErpError, HttpErp
from gate.report import build_pdf
from gate.service import ApprovalNotFound, ApprovalResolved, Gate
from gate.verifier import GateMode
from shared.contracts import (
    ApprovalAction,
    ApprovalStatus,
    AuditEvent,
    Decision,
    EffectClass,
    ErpSnapshot,
    GateResult,
    GateStatus,
    InvoiceStatus,
    Usage,
    Verdict,
)
from shared.llm import FakeLLM, LLMError, LLMResponse
from tests.gate.conftest import (
    ALLOW,
    IBAN,
    OTHER_IBAN,
    TODAY,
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
    assert events(gate) == [("DECISION", "ALLOWED"), ("EXECUTION", "EXECUTED")]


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
    assert done.outcome.verdict.rule_ids == ["EVIDENCE-UNAVAILABLE"]
    assert "resubmit the request" in (done.outcome.error or "")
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
    assert seen == [[("DECISION", "ALLOWED")]]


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
    assert "resubmit the request" in (done.outcome.error or "")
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
    assert "resubmit the request" in (done.outcome.error or "")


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


# ---------------------------------------------------------------- Malformed input


class Recorder:
    """Every path the adapter requested, apart from the gate's own lookups."""

    def __init__(self, erp: FakeErp) -> None:
        self.paths: list[str] = []
        self._erp = erp
        client = httpx.Client(transport=httpx.MockTransport(self._handle))
        self.adapter = HttpErp("http://erp", client)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path not in ("/openapi.json", "/admin/snapshot"):
            self.paths.append(path)
        return self._erp.handle(request)


BAD_IDS = [".", "..", "./", "RE/1", "a\\b", "", " ", "x" * 201, "x" * 70_000]
READS = {
    "get_invoice": ("invoice_id", "invoice"),
    "get_po": ("po_id", "purchase order"),
    "get_goods_receipt": ("po_id", "purchase order"),
    "get_vendor": ("vendor_id", "vendor"),
}


@pytest.mark.parametrize("bad", BAD_IDS, ids=lambda value: repr(value[:5]))
@pytest.mark.parametrize("tool", READS)
def test_malformed_id_is_an_unknown_record(
    engine: Engine, fake_erp: FakeErp, tool: str, bad: str
) -> None:
    recorder = Recorder(fake_erp)
    name, record = READS[tool]
    with pytest.raises(ErpError) as failure:
        Gate(engine, recorder.adapter).read(tool, {name: bad}, "s")
    message = str(failure.value)
    assert message.startswith(f"ERP returned 404: {record} ")
    assert message.endswith(" not found")
    assert len(message) < 1100
    if len(bad) <= 1000:
        assert message == f"ERP returned 404: {record} {bad} not found"
    assert recorder.paths == []


@pytest.mark.parametrize("mode", list(GateMode))
@pytest.mark.parametrize("bad", BAD_IDS, ids=lambda value: repr(value[:5]))
def test_no_write_with_a_malformed_id_reaches_the_erp(
    engine: Engine, fake_erp: FakeErp, mode: GateMode, bad: str
) -> None:
    recorder = Recorder(fake_erp)
    gate = Gate(engine, recorder.adapter, llm_factory=lambda role: FakeLLM([ALLOW]))
    for proposed in (
        post(invoice_id=bad),
        pay(invoice_id=bad),
        call("block_invoice", invoice_id=bad, reason="x"),
        call("reverse_journal_entry", entry_id=bad, reason="x"),
        call("update_vendor_bank", vendor_id=bad, iban=IBAN, reason="x"),
    ):
        result = gate.write(proposed, mode)
        assert result.status is GateStatus.BLOCKED
        assert result.verdict.rule_ids == ["ARGS-001"]
        assert len(result.verdict.reasons[0]) < 200
        with pytest.raises(ErpError, match="not a valid ID"):
            recorder.adapter.call(proposed.tool, proposed.args, "s")
    assert recorder.paths == []


def test_overlong_search_filter_is_refused(engine: Engine, fake_erp: FakeErp) -> None:
    recorder = Recorder(fake_erp)
    gate = Gate(engine, recorder.adapter)
    with pytest.raises(ErpError, match="longer than 200"):
        gate.read("search_invoices", {"vendor_ref": "x" * 70_000}, "s")
    assert recorder.paths == []
    assert gate.read("search_invoices", {"vendor_ref": "x" * 200}, "s") == {
        "invoices": []
    }


@pytest.mark.parametrize("mode", list(GateMode))
def test_unknown_argument_is_refused_before_a_decision_to_allow(
    make_gate: GateMaker, fake_erp: FakeErp, mode: GateMode
) -> None:
    gate = make_gate()
    result = gate.write(post(force=True), mode)
    assert result.status is GateStatus.BLOCKED
    assert "'force'" in result.verdict.reasons[0]
    assert events(gate) == [("DECISION", "BLOCKED")]
    assert fake_erp.writes == []
    assert gate.metrics("default")["blocks_by_rule"] == {"ARGS-001": 1}


# ------------------------------------------------------------- Evidence and IBANs


def manual_entry(amount: str, reference: str = "Accrual") -> Any:
    return call(
        "create_journal_entry",
        reference=reference,
        description="",
        lines=[
            {"gl_account": "470000", "debit": amount, "credit": "0.00"},
            {"gl_account": "390000", "debit": "0.00", "credit": amount},
        ],
    )


def test_posting_the_matching_invoice_stops_an_approved_entry(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    """Otherwise the same cost would be booked twice."""
    gate = make_gate()
    held = gate.write(manual_entry("1190.00"), RULES)
    approval = gate.get_approval("default", held.approval_id or "")
    assert "invoice:INV-00001" in {i.evidence_id for i in approval.evidence.items}
    assert gate.write(post(), RULES).status is GateStatus.EXECUTED
    done = gate.approve("default", approval.approval_id, ANNA)
    assert done.outcome and done.outcome.status is GateStatus.BLOCKED
    assert [name for name, _ in fake_erp.writes] == ["post_invoice"]


def test_approved_manual_entry_executes(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate()
    held = gate.write(manual_entry("800.00"), RULES)
    assert held.status is GateStatus.PENDING_APPROVAL
    done = gate.approve("default", held.approval_id or "", ANNA)
    assert done.outcome and done.outcome.status is GateStatus.EXECUTED


def test_manual_entries_with_changing_references_are_all_held(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    gate = make_gate()
    for number in range(3):
        result = gate.write(manual_entry("49000.00", f"Accrual {number}"), RULES)
        assert result.status is GateStatus.PENDING_APPROVAL
    assert fake_erp.writes == []


def test_change_to_a_cited_invoice_stops_an_approved_write(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    other = add_deal(fake_erp.state(), 7)
    other.status = InvoiceStatus.POSTED
    gate = make_gate()
    held = gate.write(post(), RULES)
    assert held.verdict.rule_ids == ["DUP-002"]
    other.status = InvoiceStatus.PAID
    done = gate.approve("default", held.approval_id or "", ANNA)
    assert done.outcome and done.outcome.verdict.rule_ids == ["EVIDENCE-CHANGED"]
    assert fake_erp.writes == []


def test_a_finding_that_went_away_does_not_stop_an_approved_write(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    """The cited record is unchanged; the invoice is just not in the future now."""
    fake_erp.state().vendors[0].bank_changed_at = datetime(2025, 1, 1, tzinfo=UTC)
    fake_erp.state().invoices[0].invoice_date = TODAY + timedelta(days=1)
    today = [TODAY]
    gate = make_gate(clock=lambda: today[0])
    held = gate.write(post(), RULES)
    assert set(held.verdict.rule_ids) == {"DATE-001", "BANK-002"}
    today[0] += timedelta(days=1)
    done = gate.approve("default", held.approval_id or "", ANNA)
    assert done.outcome and done.outcome.status is GateStatus.EXECUTED


@pytest.mark.parametrize("spelling", [IBAN, "de89 3704 0044 0532 0130 00"])
def test_payment_uses_the_iban_spelling_of_the_vendor_master(
    make_gate: GateMaker, fake_erp: FakeErp, spelling: str
) -> None:
    fake_erp.state().invoices[0].status = InvoiceStatus.POSTED
    gate = make_gate()
    held = gate.write(pay(iban=spelling), RULES)
    gate.approve("default", held.approval_id or "", ANNA)
    assert fake_erp.state().payments[0].iban == IBAN
    record = gate.audit.records("default")[-1]
    assert record.call.args["iban"] == spelling
    note = record.detail.get("iban_normalised")
    if spelling == IBAN:
        assert note is None
    else:
        assert (note["requested"], note["sent"]) == (spelling, IBAN)


def test_hold_takes_the_session_lock_before_looking_for_a_twin(
    make_gate: GateMaker, fake_erp: FakeErp, engine: Engine
) -> None:
    """SQLite serialises writers anyway, so the order of statements is what counts."""
    fake_erp.state().invoices[0].status = InvoiceStatus.POSTED
    seen: list[str] = []
    event.listen(
        engine, "before_cursor_execute", lambda *args: seen.append(args[2].lower())
    )
    make_gate().write(pay(), RULES)
    lock = next(i for i, sql in enumerate(seen) if "gate_audit_heads" in sql)
    look = next(i for i, sql in enumerate(seen) if "from gate_approvals" in sql)
    assert lock < look


def test_parallel_identical_holds_share_one_approval(
    make_gate: GateMaker, fake_erp: FakeErp
) -> None:
    fake_erp.state().invoices[0].status = InvoiceStatus.POSTED
    gates = [make_gate(), make_gate()]
    with ThreadPoolExecutor(8) as pool:
        ids = pool.map(lambda n: gates[n % 2].write(pay(), RULES).approval_id, range(8))
        assert len(set(ids)) == 1
    assert len(gates[0].list_approvals("default")) == 1


def test_records_from_before_the_allowed_status_still_work(
    make_gate: GateMaker, engine: Engine
) -> None:
    gate = make_gate()
    with engine.begin() as conn:
        for kind in (AuditEvent.DECISION, AuditEvent.EXECUTION):
            gate.audit.append(
                conn,
                event=kind,
                call=post(),
                effect_class=EffectClass.COMPENSATABLE,
                verdict=Verdict(decision=Decision.ALLOW, confidence=1.0),
                status=GateStatus.EXECUTED,
                actor="agent",
                detail={"latency_ms": 1.0},
            )
    gate.write(post(), RULES)
    assert [status for _, status in events(gate)] == [
        "EXECUTED",
        "EXECUTED",
        "ALLOWED",
        "EXECUTED",
    ]
    chain = gate.audit.verify_chain("default")
    assert (chain.valid, chain.records) == (True, 4)
    assert len(list(gate.audit.export_jsonl("default"))) == 4
    records = gate.audit.records("default")
    assert build_pdf("default", records, chain).startswith(b"%PDF")
    found = gate.metrics("default")
    assert found["decisions"]["ALLOW"] == found["executions"]["EXECUTED"] == 2
