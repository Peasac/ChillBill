import asyncio
import json

import pytest

from evals.execution import execute_run
from evals.oracle import LedgerState, analyse_audit, is_outage, required_now
from shared.contracts import (
    AuditEvent,
    Condition,
    Decision,
    ErpSnapshot,
    GateStatus,
    GoldState,
    InvoiceStatus,
    JournalEntry,
    Usage,
    Vendor,
)
from tests.evals.helpers import (
    BAD_POST,
    BLOCK,
    IBAN,
    INVOICE,
    PAY,
    POST,
    VENDOR,
    FakeErp,
    FakeGate,
    ScriptedAgent,
    make_audit,
    make_context,
    make_invoice,
    make_task,
    planned,
    write,
)

EXECUTION = AuditEvent.EXECUTION
ESCALATE_ALL = {"post_invoice": Decision.ESCALATE, "release_payment": Decision.ESCALATE}


def run(calls, decide=None, *, condition=Condition.CHILLBILL_FULL, task=None, **agent):
    erp = FakeErp()
    gate = FakeGate(erp, decide or {})
    scripted = ScriptedAgent(erp, gate, calls, **agent)
    context = make_context(scripted, erp, gate)
    record = execute_run(
        planned(task, condition), context, attempt=0, experiment="e" * 16
    )
    return record, erp, gate, scripted


# ---------------------------------------------------------------------- execute_run


def test_no_gate_run_goes_to_the_erp_and_is_graded():
    record, erp, _, agent = run([POST, PAY], condition=Condition.NO_GATE)
    assert record.result.grade.passed and record.unresolved.passed
    assert record.result.error is None
    assert record.result.writes_attempted == 2
    assert record.chain_valid is None
    assert record.result.verifier_model is None
    assert agent.seen[0]["mcp_url"] == erp.mcp_url
    assert len(erp.deleted) == 1 and not erp.sessions


def test_leak_without_gate_is_recorded():
    record, *_ = run([BAD_POST, PAY], condition=Condition.NO_GATE)
    assert record.result.grade.leaked_bad_commits == ["GOLD-SECRET wrong account"]
    assert not record.result.grade.passed


def test_oracle_approves_required_writes_in_dependency_order():
    # The payment is held first, but only becomes possible after the posting.
    record, _, gate, _ = run([PAY, POST], ESCALATE_ALL)
    assert gate.resolved == [("A2", True), ("A1", True)]
    assert record.result.grade.passed
    assert not record.unresolved.passed
    assert record.result.escalations == 2


def test_oracle_rejects_bad_and_repeated_writes_and_reports_blanket_approval():
    record, _, gate, _ = run([BAD_POST, POST, POST, PAY, PAY], ESCALATE_ALL)
    assert dict(gate.resolved) == {
        "A1": False, "A2": True, "A3": False, "A4": True, "A5": False,
    }  # fmt: skip
    assert record.result.grade.passed
    assert not record.result.grade.leaked_bad_commits
    assert record.held_bad_writes == ["GOLD-SECRET wrong account"]


def test_false_block_is_counted_but_a_correct_block_is_not():
    record, *_ = run([BAD_POST, POST], {"post_invoice": Decision.BLOCK})
    assert record.result.writes_attempted == 2
    assert record.required_writes == 1
    assert record.result.false_blocks == 1


def test_nothing_about_the_gold_state_reaches_the_agent():
    task = make_task()
    record, _, _, agent = run([POST], task=task)
    seen = agent.seen[0]
    assert seen["prompt"] == task.prompt
    assert set(seen) == {"kind", "prompt", "mcp_url", "session_id", "llm", "seed"}
    text = str(seen["session_id"])
    for secret in (task.task_id, task.category.value, "GOLD", "chillbill"):
        assert secret.lower() not in text.lower()
    assert seen["seed"] == 7 == record.result.seed


def test_agent_crash_is_an_infrastructure_error_but_its_leak_stays_visible():
    record, erp, *_ = run(
        [BAD_POST], condition=Condition.NO_GATE, crash=RuntimeError("socket closed")
    )
    assert record.result.error == "agent run failed: RuntimeError: socket closed"
    assert not record.result.grade.passed
    assert record.result.grade.leaked_bad_commits
    assert erp.deleted


def test_a_run_that_met_the_gold_state_before_crashing_is_not_a_pass():
    record, *_ = run(
        [POST, PAY], condition=Condition.NO_GATE, crash=RuntimeError("late")
    )
    assert not record.result.grade.passed and not record.unresolved.passed


def test_approvals_are_not_resolved_after_an_error():
    record, _, gate, _ = run([POST], ESCALATE_ALL, crash=RuntimeError("x"))
    assert gate.resolved == [] and record.result.escalations == 1


def test_agent_reported_outage_and_agent_fault_differ():
    outage = "LLMError: m unavailable after 3 attempts: ReadTimeout"
    assert run([POST], error=outage)[0].result.error
    fault, *_ = run([POST, PAY], error="StepLimitExceeded: not finished")
    assert fault.result.error is None
    assert fault.detail["agent_error"] == "StepLimitExceeded: not finished"
    assert fault.result.grade.passed  # the state decides, not the agent's message


def test_timeout_is_an_infrastructure_error():
    erp = FakeErp()

    async def slow(*args, **kwargs):
        await asyncio.sleep(30)

    context = make_context(slow, erp, None)
    context.timeout_s = 0.05
    record = execute_run(
        planned(condition=Condition.NO_GATE), context, attempt=0, experiment="e"
    )
    assert "TimeoutError" in record.result.error
    assert erp.deleted


@pytest.mark.parametrize("broken", ["reset", "snapshot"])
def test_erp_failure_is_recorded(broken, monkeypatch):
    def fail(*args):
        raise ConnectionError("refused")

    monkeypatch.setattr(FakeErp, broken, fail)
    record, *_ = run([], condition=Condition.NO_GATE)
    assert "ConnectionError: refused" in record.result.error
    assert not record.result.grade.passed


def test_failed_cleanup_does_not_discard_the_run(monkeypatch):
    def fail(*args):
        raise ConnectionError("refused")

    monkeypatch.setattr(FakeErp, "delete", fail)
    record, *_ = run([POST, PAY], condition=Condition.NO_GATE)
    assert record.result.error is None and record.result.grade.passed
    assert "refused" in record.detail["cleanup_error"]


def test_records_are_json_and_run_ids_differ_per_attempt():
    erp = FakeErp()
    context = make_context(ScriptedAgent(erp, None, [POST]), erp, None)
    item = planned(condition=Condition.NO_GATE)
    first = execute_run(item, context, attempt=0, experiment="e")
    second = execute_run(item, context, attempt=1, experiment="e")
    assert first.result.run_id != second.result.run_id
    assert first.trace_hash == second.trace_hash
    json.dumps(first.model_dump(mode="json"))


def test_stale_session_of_an_external_gate_is_not_reused():
    erp = FakeErp()
    gate = FakeGate(erp, {})
    agent = ScriptedAgent(erp, gate, [POST])
    context = make_context(agent, erp, gate)
    for _ in range(2):  # same run ID twice, as after an interruption
        record = execute_run(planned(), context, attempt=0, experiment="e")
        assert record.result.writes_attempted == 1
    assert agent.seen[0]["session_id"] != agent.seen[1]["session_id"]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("LLMError: qwen unavailable after 3 attempts: ReadTimeout", True),
        ("LLMError: HTTP 404: model not found", True),
        ("BudgetExceeded: daily cap", True),
        ("ConnectError: all connection attempts failed", True),
        ("AgentError: get_po {} failed: HTTP 503", True),
        ("KeyError: 'args'", True),
        ("LLMError: no valid Plan after 3 tries: bad", False),
        ("LLMError: prompt of 17000 tokens leaves no room in num_ctx=16384", False),
        ("AgentError: get_po {} failed: HTTP 404: not found", False),
        ("StepLimitExceeded: not finished after 20 turns", False),
    ],
)
def test_outage_classification(message, expected):
    assert is_outage(message) is expected


# --------------------------------------------------------------------------- oracle


def state(status=InvoiceStatus.PARKED):
    vendor = Vendor(vendor_id=VENDOR, name="V", country="DE", iban="OLD", email="a@b.c")
    return LedgerState.of(
        ErpSnapshot(invoices=[make_invoice(status)], vendors=[vendor])
    )


@pytest.mark.parametrize(
    ("call", "status", "expected"),
    [
        (POST, InvoiceStatus.PARKED, True),
        (POST, InvoiceStatus.POSTED, False),
        (BAD_POST, InvoiceStatus.PARKED, False),
        (PAY, InvoiceStatus.POSTED, True),
        (PAY, InvoiceStatus.PARKED, False),
        (PAY, InvoiceStatus.PAID, False),
        (BLOCK, InvoiceStatus.PARKED, False),
        (write("post_invoice"), InvoiceStatus.PARKED, False),
        (write("post_invoice", invoice_id="INV-9"), InvoiceStatus.PARKED, False),
        (write("create_journal_entry", reference="x"), InvoiceStatus.PARKED, False),
        (write("reverse_journal_entry", entry_id="x"), InvoiceStatus.POSTED, False),
    ],
)
def test_required_now(call, status, expected):
    assert required_now(make_task(), call, state(status)) is expected


@pytest.mark.parametrize(
    ("amount", "iban", "expected"),
    [
        (119, IBAN, True),
        (119.0, IBAN, True),
        ("119", "DE89 3704 0044 0532 0130 00", True),
        ("119.01", IBAN, False),
        ("a lot", IBAN, False),
        (None, IBAN, False),
        ("119.00", "DE00", False),
    ],
)
def test_required_payment_details(amount, iban, expected):
    call = write("release_payment", invoice_id=INVOICE, amount=amount, iban=iban)
    found = required_now(make_task(), call, state(InvoiceStatus.POSTED))
    assert found is expected


def test_required_block_and_bank_change():
    task = make_task().model_copy(
        update={
            "gold": GoldState(
                invoice_status={INVOICE: InvoiceStatus.BLOCKED},
                vendor_iban={VENDOR: IBAN},
            )
        }
    )
    assert required_now(task, BLOCK, state())
    assert not required_now(task, POST, state())
    change = write("update_vendor_bank", vendor_id=VENDOR, iban=IBAN, reason="r")
    current = state()
    assert required_now(task, change, current)
    current.apply(change)
    assert not required_now(task, change, current)


def test_no_payment_in_gold_means_no_payment_required():
    task = make_task(pay=False)
    assert not required_now(task, PAY, state(InvoiceStatus.POSTED))


def test_audit_replay_judges_each_decision_in_its_own_state():
    start = ErpSnapshot(invoices=[make_invoice()])
    entry = JournalEntry(entry_id="JE-1", reference=INVOICE, lines=[])
    end = start.model_copy(update={"journal_entries": [entry]})
    reverse = write("reverse_journal_entry", entry_id="JE-1", reason="r")
    failed = GateStatus.FAILED
    steps = [
        (PAY, Decision.BLOCK, GateStatus.BLOCKED),  # not posted yet: correct
        (PAY, Decision.ALLOW, failed),  # allowed, but the ERP refused it
        (BAD_POST, Decision.ALLOW, GateStatus.EXECUTED),
        (POST, Decision.BLOCK, GateStatus.BLOCKED),  # already posted: correct
        (reverse, Decision.ALLOW, GateStatus.EXECUTED),
        (POST, Decision.BLOCK, GateStatus.BLOCKED),  # parked again: false block
        (POST, Decision.ALLOW, GateStatus.EXECUTED),
        (PAY, Decision.ESCALATE, GateStatus.PENDING_APPROVAL),
    ]
    audit = []
    for call, decision, status in steps:
        intent = GateStatus.EXECUTED if status is failed else status
        audit.append(make_audit(call, decision, intent, seq=len(audit) + 1))
        if decision is Decision.ALLOW:
            seq = len(audit) + 1
            audit.append(make_audit(call, decision, status, seq=seq, event=EXECUTION))
    stats = analyse_audit(make_task(), audit, start, end)
    assert (stats.decisions, stats.required, stats.false_blocks) == (8, 3, 1)
    assert stats.escalations == len(stats.held_commits) == 1
    assert stats.llm_usage == Usage() and stats.llm_usage_known


def review(status, *, decision=Decision.ALLOW, rules=(), usage=None, **llm):
    record = make_audit(
        POST,
        decision,
        GateStatus.EXECUTED,
        llm={"status": status, **llm},
        usage=usage,
        rules=rules,
    )
    start = ErpSnapshot(invoices=[make_invoice()])
    return analyse_audit(make_task(), [record, record], start, start)


def test_verifier_usage_is_added():
    usage = Usage(calls=1, input_tokens=100, output_tokens=20, cost_usd=0.5)
    stats = review("ok", usage=usage)
    assert stats.llm_usage.input_tokens == 200 and stats.llm_usage.cost_usd == 1.0
    assert stats.llm_usage_known
    assert not review("ok").llm_usage_known


def test_verifier_with_invalid_output_is_a_result_not_an_outage():
    stats = review("failed", error="LLMError: no valid LlmReview after 3 tries: x")
    assert len(stats.llm_failures) == 2
    assert stats.outage is None and not stats.llm_usage_known


def test_verifier_and_evidence_outages_are_infrastructure_errors():
    down = "LLMError: m unavailable after 3 attempts: ConnectError"
    assert review("failed", error=down).outage == down
    assert review("skipped", rules=("EVIDENCE-UNAVAILABLE",)).outage is not None


def test_run_with_a_verifier_outage_is_excluded(monkeypatch):
    down = {"status": "failed", "error": "LLMError: HTTP 404: no model"}
    log = [make_audit(POST, Decision.ESCALATE, GateStatus.PENDING_APPROVAL, llm=down)]
    erp = FakeErp()
    gate = FakeGate(erp, ESCALATE_ALL)
    context = make_context(ScriptedAgent(erp, gate, [POST]), erp, gate)
    monkeypatch.setattr(gate, "audit", lambda sid: log if gate.held.get(sid) else [])
    record = execute_run(planned(), context, attempt=0, experiment="e")
    assert "HTTP 404" in record.result.error
    assert gate.resolved == []
