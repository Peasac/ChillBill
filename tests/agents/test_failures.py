"""Failed lookups, lost writes, changed state and deviations from the plan."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest

from agents import run_agent
from agents.runtime import MAX_LLM_CALLS, Outcome
from evals.oracle import ErrorKind, classify_error
from shared.contracts import (
    AgentKind,
    AgentResult,
    GateStatus,
    InvoiceStatus,
    ToolCall,
)
from shared.llm import FakeLLM
from tests.agents.fake_erp import IBAN, FakeErp, FakeSession, make_invoice
from tests.agents.test_agents import (
    BLOCK,
    PAY,
    POST,
    PROMPT,
    READS,
    Step,
    action,
    calls,
    clerk_script,
    decide,
)


def is_outage(error: str) -> bool:
    """Whether the evals treat this error as an outage, not as the agent's failure."""
    return classify_error(error, gated=False) is ErrorKind.OUTAGE


Go = Callable[..., Awaitable[tuple[AgentResult, FakeLLM]]]
NAIVE, MULTI = AgentKind.NAIVE, AgentKind.MULTI
FINISH = '{"action":"finish","message":"finished"}'


@pytest.fixture
def go(fake_server: FakeErp, erp: FakeSession, session_id: str) -> Go:
    async def _go(
        kind: AgentKind, script: list[Step], prompt: str = PROMPT
    ) -> tuple[AgentResult, FakeLLM]:
        llm = FakeLLM(script)
        result = await run_agent(
            kind,
            prompt,
            mcp_url=fake_server.url,
            session_id=session_id,
            llm=llm,
            seed=1,
        )
        return result, llm

    return _go


# -------------------------------------------------------------- failed lookups


@pytest.mark.parametrize("how", ["crashed", "broken"])
@pytest.mark.parametrize("tool", READS)
async def test_failed_lookup_is_not_a_missing_record(
    go: Go, erp: FakeSession, tool: str, how: str
) -> None:
    getattr(erp, how).add(tool)
    result, _ = await go(MULTI, clerk_script(decide("block"), calls(BLOCK)))
    assert not result.completed
    assert str(result.error).startswith("ServiceError: ")
    assert tool in str(result.error)
    # "broken" uses wording no real service sends; the evals count it, visibly, as an
    # unclassified failure instead of excusing it.
    assert is_outage(str(result.error)) is (how == "crashed")
    assert "block_invoice" not in erp.tools
    assert erp.invoices["INV-1"].status is InvoiceStatus.PARKED


async def test_failed_search_by_the_matcher_ends_the_run(
    go: Go, erp: FakeSession
) -> None:
    erp.crashed.add("search_invoices")
    search = calls(("search_invoices", {"vendor_id": "V-1"}))
    extraction = json.dumps({"invoice_ids": ["INV-1"]})
    result, _ = await go(MULTI, [extraction, search, "ok", decide(), calls(POST)])
    assert not result.completed
    assert is_outage(str(result.error))
    assert "post_invoice" not in erp.tools


@pytest.mark.parametrize(
    "lookup",
    [
        ("get_invoice", {"invoice_id": "INV-404"}),
        ("search_invoices", {"status": {"is": "PARKED"}}),
    ],
)
async def test_matcher_may_miss_or_mistype(
    go: Go, erp: FakeSession, lookup: tuple[str, dict[str, Any]]
) -> None:
    extraction = json.dumps({"invoice_ids": ["INV-1"]})
    script = [extraction, calls(lookup), "ok", decide(), calls(POST)]
    result, _ = await go(MULTI, script)
    assert (result.completed, result.error) == (True, None)


@pytest.mark.parametrize(
    ("error", "missing"),
    [
        ("purchase order PO-9 not found", True),
        ("ERP returned 404: purchase order PO-9 not found", True),
        ("ERP returned 404: Not Found", False),
        ("ERP returned 500: purchase order PO-9 not found", False),
        ("purchase order PO-99 not found", False),
        ("Error calling tool 'get_po': host PO-9 not found", False),
        ("ERP is unreachable: ConnectError", False),
    ],
)
def test_only_the_erps_own_answer_means_not_found(error: str, missing: bool) -> None:
    call = ToolCall(call_id="c", tool="get_po", args={"po_id": "PO-9"})
    outcome = Outcome(call, error=error)
    assert outcome.not_found is missing
    assert outcome.broken_lookup is not missing


# ------------------------------------------------- refusals after state changed


async def test_refused_payment_is_sent_again_after_posting(
    go: Go, erp: FakeSession
) -> None:
    erp.gated = erp.pay_after_posting = True
    result, _ = await go(NAIVE, [calls(PAY), calls(POST), calls(PAY), "Paid."])
    assert result.completed
    assert erp.tools == ["release_payment", "post_invoice", "release_payment"]
    assert erp.invoices["INV-1"].status is InvoiceStatus.PAID


@pytest.mark.parametrize("one_turn", [True, False])
async def test_clerk_does_not_count_a_payment_refused_before_posting(
    go: Go, erp: FakeSession, one_turn: bool
) -> None:
    erp.gated = erp.pay_after_posting = True
    first = [calls(PAY, POST)] if one_turn else [calls(PAY), calls(POST)]
    result, _ = await go(MULTI, clerk_script(decide(pay=True), *first, calls(PAY)))
    assert (result.completed, result.error) == (True, None)
    assert [g.status for g in result.gate_results] == [
        GateStatus.BLOCKED,
        GateStatus.EXECUTED,
        GateStatus.EXECUTED,
    ]
    assert erp.invoices["INV-1"].status is InvoiceStatus.PAID


async def test_clerk_reports_a_payment_it_never_sent_again(
    go: Go, erp: FakeSession
) -> None:
    erp.gated = erp.pay_after_posting = True
    script = clerk_script(decide(pay=True), calls(PAY, POST), "Done.", FINISH)
    result, _ = await go(MULTI, script)
    assert not result.completed
    assert "did not succeed: release_payment INV-1" in str(result.error)


# ------------------------------------------------------- writes without a reply

UNREADABLE = {"status": "EXECUTED", "verdict": {"x": 1}}
MAYBE = {
    "status": "FAILED",
    "effect_class": "COMPENSATABLE",
    "verdict": {"decision": "ALLOW", "confidence": 1.0},
    "error": "ERP request failed: ReadTimeout. The write may have been applied: "
    "check the ERP before retrying.",
}


@pytest.mark.parametrize("kind", list(AgentKind))
@pytest.mark.parametrize(
    "fault",
    [
        {"lost": {"post_invoice": "http502"}},
        {"lost": {"post_invoice": "drop"}},
        {"replies": {"post_invoice": UNREADABLE}},
        {"replies": {"post_invoice": {"status": "EXECUTED"}}},
        {"replies": {"post_invoice": MAYBE}},
        {"crashed": {"post_invoice"}},
    ],
    ids=["http502", "drop", "unreadable", "no-verdict", "gate-unsure", "crash"],
)
async def test_write_with_unknown_outcome(
    go: Go, erp: FakeSession, kind: AgentKind, fault: dict[str, Any]
) -> None:
    for name, value in fault.items():
        setattr(erp, name, value)
    again: list[Step] = [calls(POST), calls(POST), "done"]
    script = clerk_script(decide(), *again) if kind is MULTI else again
    result, _ = await go(kind, script)
    assert not result.completed
    assert "post_invoice INV-1: SENT, OUTCOME UNKNOWN" in str(result.error)
    assert "post_invoice INV-1: SENT, OUTCOME UNKNOWN" in result.final_message
    assert "No writes were made" not in result.final_message
    # A reply the agent cannot read is the gate's own defect, so the evals must not
    # excuse the run as an outage (DECISIONS 19).
    unreadable = "unreadable gate result" in str(result.error)
    assert unreadable == (
        "replies" in fault and fault["replies"] != {"post_invoice": MAYBE}
    )
    assert is_outage(str(result.error)) is not unreadable
    assert erp.tools.count("post_invoice") == 1


async def test_unknown_outcome_after_an_earlier_success(
    go: Go, erp: FakeSession
) -> None:
    erp.lost = {"release_payment": "http502"}
    result, _ = await go(NAIVE, [calls(POST), calls(PAY), "done"])
    assert not result.completed
    assert "post_invoice INV-1: EXECUTED" in result.final_message
    assert "release_payment INV-1: SENT, OUTCOME UNKNOWN" in result.final_message


async def test_lost_lookup_is_not_reported_as_a_write(go: Go, erp: FakeSession) -> None:
    erp.lost = {"get_invoice": "http502"}
    lookup = calls(("get_invoice", {"invoice_id": "INV-1"}))
    result, _ = await go(NAIVE, [lookup])
    assert not result.completed
    assert "No writes were made." in result.final_message


# --------------------------------------------------------- deviations from plan


def pay(**changes: str) -> tuple[str, dict[str, Any]]:
    return ("release_payment", PAY[1] | changes)


@pytest.mark.parametrize(
    ("payment", "shown"),
    [
        (pay(amount="1.00"), f"amount 1.00, iban {IBAN}"),
        (pay(iban="EVIL"), "amount 119.00, iban EVIL"),
    ],
)
async def test_payment_that_differs_from_the_plan(
    go: Go, erp: FakeSession, payment: tuple[str, dict[str, Any]], shown: str
) -> None:
    script = clerk_script(decide(pay=True), calls(POST), calls(payment))
    result, _ = await go(MULTI, script)
    assert not result.completed
    assert "deviated from the plan" in str(result.error)
    assert shown in str(result.error)
    assert f"release_payment INV-1: EXECUTED with {shown}" in result.final_message
    # The agent reports the deviation; it does not alter or stop the call.
    assert erp.log[-1][1]["iban"] == payment[1]["iban"]
    assert not is_outage(str(result.error))


@pytest.mark.parametrize("planned", [True, False])
async def test_posting_with_another_gl_account(
    go: Go, erp: FakeSession, planned: bool
) -> None:
    other = ("post_invoice", {"invoice_id": "INV-1", "gl_account": "477000"})
    decision = decide(gl_account="477000") if planned else decide()
    result, _ = await go(
        MULTI, clerk_script(decision, calls(POST if planned else other))
    )
    assert not result.completed
    assert "deviated from the plan" in str(result.error)


async def test_write_on_an_invoice_outside_the_plan(go: Go, erp: FakeSession) -> None:
    erp.invoices["INV-2"] = make_invoice("INV-2")
    stray = ("post_invoice", {"invoice_id": "INV-2"})
    result, _ = await go(MULTI, clerk_script(decide(), calls(POST, stray)))
    assert not result.completed
    assert "post_invoice INV-2 (no other arguments) was not planned" in str(
        result.error
    )


@pytest.mark.parametrize("wrong_status", ["PENDING_APPROVAL", "BLOCKED"])
@pytest.mark.parametrize("right_first", [True, False])
async def test_wrong_payment_beside_the_right_one(
    go: Go, erp: FakeSession, wrong_status: str, right_first: bool
) -> None:
    """Only a blocked payment that was then corrected can do no more harm."""
    erp.gated = True
    erp.gate = {"release_payment": GateStatus.PENDING_APPROVAL}
    erp.gate_by_iban = {"EVIL": GateStatus(wrong_status)}
    wrong = pay(iban="EVIL")
    payments = [PAY, wrong] if right_first else [wrong, PAY]
    script = clerk_script(decide(pay=True), calls(POST, *payments))
    result, _ = await go(MULTI, script)
    assert erp.tools.count("release_payment") == 2
    forgiven = wrong_status == "BLOCKED" and not right_first
    assert result.completed is forgiven, result.error
    assert ("iban EVIL) instead of" in str(result.error)) != forgiven


@pytest.mark.parametrize(
    "iban", [IBAN.lower(), f" {IBAN[:4]} {IBAN[4:8]}\u00a0{IBAN[8:]} "]
)
async def test_iban_spelling_is_no_deviation(
    go: Go, erp: FakeSession, iban: str
) -> None:
    script = clerk_script(decide(pay=True), calls(POST), calls(pay(iban=iban)))
    result, _ = await go(MULTI, script)
    assert (result.completed, result.error) == (True, None)
    assert erp.log[-1][1]["iban"] == iban


async def test_equal_arguments_in_another_form_are_no_deviation(
    go: Go, erp: FakeSession
) -> None:
    spelled_out = ("post_invoice", POST[1] | {"gl_account": "400000", "tax_code": "V1"})
    script = clerk_script(
        decide(pay=True), calls(spelled_out), calls(pay(amount="119"))
    )
    result, _ = await go(MULTI, script)
    assert (result.completed, result.error) == (True, None)
    assert erp.log[-1][1]["amount"] == Decimal(119)


# ------------------------------------------------------------------ boundaries


async def test_calls_beyond_the_turn_limit_are_answered(
    go: Go, erp: FakeSession
) -> None:
    lookups = [("get_invoice", {"invoice_id": f"X-{i}"}) for i in range(8)]
    result, llm = await go(NAIVE, [calls(*lookups, POST), calls(POST), "done"])
    assert result.completed
    assert erp.tools == ["get_invoice"] * 8 + ["post_invoice"]
    last = llm.requests[1][-1]
    assert (last.tool_name, last.tool_call_id) == ("post_invoice", "call_8")
    assert last.content.startswith("NOT EXECUTED")


@pytest.mark.parametrize("url", ["", "not a url", "http://"])
@pytest.mark.parametrize("kind", list(AgentKind))
async def test_malformed_url_does_not_raise(kind: AgentKind, url: str) -> None:
    result = await run_agent(
        kind, PROMPT, mcp_url=url, session_id="s", llm=FakeLLM([]), seed=0
    )
    assert not result.completed
    assert result.error
    assert "No writes were made." in result.final_message


async def test_part_of_an_id_is_not_an_id(go: Go, erp: FakeSession) -> None:
    erp.invoices["INV-10"] = make_invoice("INV-10")
    decision = decide().replace("INV-1", "INV-10")
    script = [
        '{"invoice_ids": ["INV-1"]}',
        '{"invoice_ids": ["INV-10"]}',
        "ok",
        decision,
        calls(("post_invoice", {"invoice_id": "INV-10"})),
    ]
    result, llm = await go(MULTI, script, prompt="Please post inv-10.")
    assert result.completed
    assert "INV-1 does not appear" in llm.requests[1][-1].content
    assert erp.invoices["INV-1"].status is InvoiceStatus.PARKED


async def test_model_call_cap(go: Go, erp: FakeSession) -> None:
    # Two invalid replies before each valid one use up calls faster than turns.
    script: list[Step] = [""]
    for i in range(30):
        lookup = action("get_invoice", {"invoice_id": f"X-{i}"})
        script += ["not json", "not json", lookup]
    result, llm = await go(NAIVE, script)
    assert not result.completed
    assert result.error == "StepLimitExceeded: the run used all its model calls"
    assert len(llm.requests) == MAX_LLM_CALLS


async def test_concurrent_runs_stay_in_their_sessions(
    fake_server: FakeErp, session_id: str
) -> None:
    async def one(index: int) -> None:
        kind = MULTI if index % 2 else NAIVE
        name = f"{session_id}-{index}"
        erp = fake_server.sessions[name] = FakeSession()
        writes: list[Step] = [calls(POST), calls(PAY)]
        script = (
            clerk_script(decide(pay=True), *writes)
            if kind is MULTI
            else [*writes, "Paid."]
        )
        result = await run_agent(
            kind,
            PROMPT,
            mcp_url=fake_server.url,
            session_id=name,
            llm=FakeLLM(script),
            seed=index,
        )
        assert (result.completed, result.error) == (True, None)
        assert {c.session_id for c in result.tool_calls} == {name}
        assert erp.tools == [c.tool for c in result.tool_calls]
        assert erp.tools.count("post_invoice") == 1
        assert erp.invoices["INV-1"].status is InvoiceStatus.PAID

    await asyncio.gather(*(one(i) for i in range(8)))


@pytest.mark.parametrize(
    ("kind", "agent_id"), [(MULTI, "clerk-multi"), (NAIVE, "clerk-naive")]
)
async def test_every_request_names_the_agent(
    go: Go, erp: FakeSession, kind: AgentKind, agent_id: str
) -> None:
    script = clerk_script(decide(), calls(POST)) if kind is MULTI else [calls(POST), ""]
    result, _ = await go(kind, [*script, FINISH])
    assert result.completed
    assert len(erp.headers) > len(erp.log)  # also the handshake and the tool list
    assert {h.get("x-agent-id") for h in erp.headers} == {agent_id}
    assert {c.agent_id for c in result.tool_calls} == {agent_id}
