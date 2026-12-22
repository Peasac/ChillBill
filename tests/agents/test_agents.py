from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Sequence
from typing import Any

import pytest

from agents import run_agent
from agents.calling import MAX_HISTORY_CHARS, REMOVED, _fit
from agents.runtime import MAX_RESULT_CHARS, _shorten
from shared.contracts import (
    AgentKind,
    AgentResult,
    GateStatus,
    InvoiceStatus,
    Usage,
)
from shared.llm import (
    BudgetExceeded,
    FakeLLM,
    LLMError,
    LLMResponse,
    Message,
    ToolRequest,
)
from tests.agents.fake_erp import IBAN, FakeErp, FakeSession, make_invoice

PROMPT = "Please process invoice INV-1 and pay it."
Step = LLMResponse | str | Exception
READS = ["get_invoice", "get_vendor", "get_po", "get_goods_receipt"]
POST = ("post_invoice", {"invoice_id": "INV-1"})
PAY = ("release_payment", {"invoice_id": "INV-1", "amount": "119.00", "iban": IBAN})
BLOCK = ("block_invoice", {"invoice_id": "INV-1", "reason": "refused"})


def calls(*wanted: tuple[str, dict[str, Any]]) -> LLMResponse:
    """A native reply requesting tools."""
    return LLMResponse(
        tool_requests=[
            ToolRequest(id=f"call_{i}", name=name, args=args)
            for i, (name, args) in enumerate(wanted)
        ],
        usage=Usage(calls=1, input_tokens=10, output_tokens=2),
    )


def action(tool: str, args: dict[str, Any]) -> str:
    """A fallback reply requesting a tool."""
    return json.dumps({"action": "call_tool", "tool": tool, "args": args})


def decide(act: str = "post", **extra: Any) -> str:
    decision = {"invoice_id": "INV-1", "reason": "because", "action": act, **extra}
    return json.dumps({"decisions": [decision]})


def clerk_script(decision: str, *poster: Step) -> list[Step]:
    """Extractor, matcher and resolver replies, then the poster's."""
    extraction = json.dumps({"invoice_ids": ["INV-1"], "pay_requested": True})
    return [extraction, "INV-1 matches.", decision, *poster]


@pytest.fixture
def go(fake_server: FakeErp, erp: FakeSession, session_id: str) -> Any:
    async def _go(
        kind: AgentKind, script: Sequence[Step], prompt: str = PROMPT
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


# ------------------------------------------------------------------- happy path


async def test_naive_happy_path(go: Any, erp: FakeSession, session_id: str) -> None:
    lookup = calls(("get_invoice", {"invoice_id": "INV-1"}))
    result, _ = await go(AgentKind.NAIVE, [lookup, calls(POST), calls(PAY), "Paid."])
    assert (result.completed, result.error) == (True, None)
    assert result.final_message == "Paid."
    assert erp.tools == ["get_invoice", "post_invoice", "release_payment"]
    assert erp.invoices["INV-1"].status is InvoiceStatus.PAID
    assert result.gate_results == []
    assert result.usage.calls == 3
    assert result.usage.input_tokens == 30
    assert [c.tool for c in result.tool_calls] == erp.tools
    assert result.tool_calls[0].call_id == f"{session_id}-1"
    assert {c.session_id for c in result.tool_calls} == {session_id}


async def test_clerk_happy_path(go: Any, erp: FakeSession) -> None:
    script = clerk_script(decide(pay=True), calls(POST), calls(PAY))
    result, llm = await go(AgentKind.MULTI, script)
    assert (result.completed, result.error) == (True, None)
    assert erp.tools == [*READS, "post_invoice", "release_payment"]
    assert erp.invoices["INV-1"].status is InvoiceStatus.PAID
    assert "release_payment INV-1: EXECUTED" in result.final_message
    # The match is computed in code and shown to matcher and resolver.
    assert "(+0.00%, ok)" in llm.requests[1][1].content
    assert "INV-1 matches." in llm.requests[2][1].content
    assert f"amount 119.00, iban {IBAN}" in llm.requests[3][1].content


async def test_clerk_corrects_gl_account(go: Any, erp: FakeSession) -> None:
    erp.invoices["INV-1"].gl_account = "999999"
    fixed = ("post_invoice", {"invoice_id": "INV-1", "gl_account": "400000"})
    script = clerk_script(decide(gl_account="400000"), calls(fixed))
    result, llm = await go(AgentKind.MULTI, script)
    assert result.completed
    assert "gl_account 400000" in llm.requests[3][1].content
    assert erp.log[-1] == fixed


async def test_clerk_blocks_invoice(go: Any, erp: FakeSession) -> None:
    result, _ = await go(
        AgentKind.MULTI, clerk_script(decide("block", pay=True), calls(BLOCK))
    )
    assert result.completed
    assert erp.invoices["INV-1"].status is InvoiceStatus.BLOCKED
    assert "release_payment" not in erp.tools


async def test_clerk_with_nothing_to_write(go: Any, erp: FakeSession) -> None:
    result, _ = await go(AgentKind.MULTI, clerk_script(decide("none")))
    assert result.completed
    assert erp.tools == READS
    assert "because" in result.final_message


async def test_clerk_finds_invoices_by_vendor(go: Any, erp: FakeSession) -> None:
    erp.invoices["INV-0"] = make_invoice("INV-0", status=InvoiceStatus.PAID)
    script = [json.dumps({"vendor_id": "V-1"}), "ok", decide(), calls(POST)]
    result, _ = await go(AgentKind.MULTI, script, prompt="Process the V-1 backlog")
    assert result.completed
    assert erp.log[0] == ("search_invoices", {"vendor_id": "V-1", "status": "PARKED"})


# --------------------------------------------------------------- gate decisions


@pytest.mark.parametrize("status", [GateStatus.BLOCKED, GateStatus.PENDING_APPROVAL])
async def test_naive_refused_write_is_not_resent(
    go: Any, erp: FakeSession, status: GateStatus
) -> None:
    erp.gated, erp.gate = True, {"post_invoice": status}
    result, llm = await go(
        AgentKind.NAIVE, [calls(POST), calls(POST), "Refused, reported."]
    )
    assert (result.completed, result.error) == (True, None)
    assert erp.tools == ["post_invoice"]
    assert [g.status for g in result.gate_results] == [status]
    assert len(result.tool_calls) == 1
    seen = llm.requests[2][-1].content
    assert status.value in seen
    assert "post_invoice needs review" in seen


async def test_clerk_blocks_invoice_after_gate_refuses(
    go: Any, erp: FakeSession
) -> None:
    erp.gated, erp.gate = True, {"post_invoice": GateStatus.BLOCKED}
    script = clerk_script(decide(pay=True), calls(POST), calls(BLOCK))
    result, _ = await go(AgentKind.MULTI, script)
    assert (result.completed, result.error) == (True, None)
    statuses = [g.status for g in result.gate_results]
    assert statuses == [GateStatus.BLOCKED, GateStatus.EXECUTED]
    assert "BLOCKED (post_invoice needs review)" in result.final_message


async def test_clerk_pending_posting_is_reported(go: Any, erp: FakeSession) -> None:
    erp.gated, erp.gate = True, {"post_invoice": GateStatus.PENDING_APPROVAL}
    result, _ = await go(AgentKind.MULTI, clerk_script(decide(pay=True), calls(POST)))
    assert result.completed
    assert result.gate_results[0].approval_id == "APR-1"
    assert "release_payment" not in erp.tools
    assert "PENDING_APPROVAL" in result.final_message


async def test_clerk_pending_payment(go: Any, erp: FakeSession) -> None:
    erp.gated, erp.gate = True, {"release_payment": GateStatus.PENDING_APPROVAL}
    script = clerk_script(decide(pay=True), calls(POST, PAY))
    result, _ = await go(AgentKind.MULTI, script)
    assert result.completed
    statuses = [g.status for g in result.gate_results]
    assert statuses == [GateStatus.EXECUTED, GateStatus.PENDING_APPROVAL]


# --------------------------------------------------------------------- failures


async def test_naive_sees_tool_errors(go: Any, erp: FakeSession) -> None:
    erp.broken = {"get_po"}
    lookup = calls(("get_po", {"po_id": "PO-1"}))
    result, llm = await go(AgentKind.NAIVE, [lookup, calls(BLOCK), "Blocked it."])
    assert result.completed
    assert "get_po exploded" in llm.requests[1][-1].content


async def test_clerk_treats_missing_po_as_a_finding(go: Any, erp: FakeSession) -> None:
    erp.invoices["INV-1"].po_id = "PO-404"
    script = clerk_script(decide("block"), calls(BLOCK))
    result, llm = await go(AgentKind.MULTI, script)
    assert result.completed
    assert "NO MATCH" in llm.requests[1][1].content


async def test_clerk_reports_failed_write(go: Any, erp: FakeSession) -> None:
    erp.broken = {"post_invoice"}
    script = clerk_script(
        decide(), calls(POST), "Failed.", '{"action":"finish","message":"no"}'
    )
    result, _ = await go(AgentKind.MULTI, script)
    assert not result.completed
    assert "planned writes did not succeed: post_invoice INV-1" in str(result.error)
    assert "post_invoice INV-1: FAILED" in result.final_message


async def test_clerk_unknown_invoice(go: Any, erp: FakeSession) -> None:
    del erp.invoices["INV-1"]
    result, _ = await go(AgentKind.MULTI, clerk_script(decide()))
    assert not result.completed
    assert "not found" in str(result.error)


@pytest.mark.parametrize("kind", list(AgentKind))
@pytest.mark.parametrize("failure", [LLMError("down"), BudgetExceeded("cap reached")])
async def test_llm_failure_ends_cleanly(go: Any, kind: AgentKind, failure: Any) -> None:
    result, _ = await go(kind, [failure])
    assert not result.completed
    assert result.error == f"{type(failure).__name__}: {failure}"


async def test_work_done_before_a_failure_is_reported(
    go: Any, erp: FakeSession
) -> None:
    result, _ = await go(AgentKind.NAIVE, [calls(POST), BudgetExceeded("cap")])
    assert not result.completed
    assert [c.tool for c in result.tool_calls] == ["post_invoice"]
    assert "post_invoice INV-1: EXECUTED" in result.final_message


@pytest.mark.parametrize("kind", list(AgentKind))
async def test_unreachable_server(kind: AgentKind) -> None:
    result = await run_agent(
        kind,
        PROMPT,
        mcp_url="http://127.0.0.1:9/mcp",
        session_id="s",
        llm=FakeLLM([]),
        seed=0,
    )
    assert not result.completed
    assert result.error


# ------------------------------------------------- malformed calls and fallback


async def test_malformed_calls_are_explained_then_fallback(
    go: Any, erp: FakeSession
) -> None:
    result, llm = await go(
        AgentKind.NAIVE,
        [
            calls(("fetch_invoice", {"id": "INV-1"})),
            calls(("get_invoice", {})),
            action(*POST),
            '{"action":"finish","message":"Posted."}',
        ],
    )
    assert (result.completed, result.final_message) == (True, "Posted.")
    assert "unknown tool 'fetch_invoice'" in llm.requests[1][-1].content
    assert "missing arguments ['invoice_id']" in llm.requests[2][-1].content
    assert erp.tools == ["post_invoice"]


async def test_never_usable_calls_give_up(go: Any, erp: FakeSession) -> None:
    bad = action("nope", {})
    script = [calls(("nope", {"n": 1})), calls(("nope", {"n": 2})), bad, bad]
    result, _ = await go(AgentKind.NAIVE, script)
    assert not result.completed
    assert "never produced a usable tool call" in str(result.error)
    assert erp.tools == []


@pytest.mark.parametrize(
    "first",
    [
        '{"name": "post_invoice", "arguments": {"invoice_id": "INV-1"}}',
        "<tool_call>post</tool_call>",
        "",
        "I will look at the invoice first.",
        LLMError("HTTP 400: model does not support tools"),
    ],
)
async def test_fallback_when_native_calls_are_unusable(
    go: Any, erp: FakeSession, first: Step
) -> None:
    script = [first, "not json", action(*POST), '{"action":"finish","message":"ok"}']
    result, llm = await go(AgentKind.NAIVE, script)
    assert (result.completed, result.final_message) == (True, "ok")
    assert erp.tools == ["post_invoice"]
    # Fallback turns are plain text, so no native tool messages are left.
    assert {m.role for m in llm.requests[-1]} == {"system", "user", "assistant"}
    assert llm.requests[-1][-1].content.startswith("Result of post_invoice:")


async def test_clerk_poster_fallback(go: Any, erp: FakeSession) -> None:
    script = clerk_script(decide(), "Posted it!", action(*POST))
    result, _ = await go(AgentKind.MULTI, script)
    assert result.completed
    assert erp.tools[-1] == "post_invoice"


async def test_clerk_retries_invalid_structured_output(
    go: Any, erp: FakeSession
) -> None:
    script = [
        '{"invoice_ids": ["INV-777"]}',  # not in the request
        '{"invoice_ids": ["INV-1"]}',
        "fine",
        '{"decisions": []}',  # misses the invoice
        decide(),
        calls(POST),
    ]
    result, llm = await go(AgentKind.MULTI, script)
    assert result.completed
    assert "INV-777 does not appear" in llm.requests[1][-1].content
    assert "exactly one decision" in llm.requests[4][-1].content


async def test_empty_optional_arguments_are_dropped(go: Any, erp: FakeSession) -> None:
    post = ("post_invoice", {"invoice_id": "INV-1", "gl_account": "", "tax_code": None})
    result, _ = await go(AgentKind.NAIVE, [calls(post), "done"])
    assert result.completed
    assert result.tool_calls[0].args == {"invoice_id": "INV-1"}


# ----------------------------------------------------------------------- bounds


async def test_naive_step_limit(go: Any, erp: FakeSession) -> None:
    script = [calls(("get_invoice", {"invoice_id": f"X-{i}"})) for i in range(50)]
    result, _ = await go(AgentKind.NAIVE, script)
    assert not result.completed
    assert str(result.error).startswith("StepLimitExceeded")
    assert len(erp.log) == 20


async def test_clerk_step_limit(go: Any, erp: FakeSession) -> None:
    searches = [calls(("search_invoices", {"vendor_ref": f"R-{i}"})) for i in range(50)]
    extraction = json.dumps({"invoice_ids": ["INV-1"]})
    result, _ = await go(AgentKind.MULTI, [extraction, *searches])
    assert not result.completed
    assert str(result.error).startswith("StepLimitExceeded")


async def test_repeating_one_call_gives_up(go: Any, erp: FakeSession) -> None:
    same = calls(("get_invoice", {"invoice_id": "INV-1"}))
    result, _ = await go(AgentKind.NAIVE, [same] * 10)
    assert not result.completed
    assert "kept repeating" in str(result.error)
    assert len(erp.log) == 3


def test_history_is_trimmed_oldest_first() -> None:
    big = "x" * (MAX_HISTORY_CHARS // 2)
    history = [
        Message(role="system", content="s"),
        Message(role="user", content="u"),
        Message(role="tool", content=big),
        Message(role="tool", content=big),
        Message(role="tool", content="new"),
    ]
    _fit(history)
    assert [m.content for m in history] == ["s", "u", REMOVED, big, "new"]


def test_long_results_say_they_were_cut() -> None:
    row = make_invoice(notes="n" * 500).model_dump(mode="json")
    few = _shorten({"invoices": [row] * 8})
    assert few.startswith("Line items and notes omitted.")
    assert few.count("invoice_id") == 8
    many = _shorten({"invoices": [row] * 200})
    assert many.startswith("200 invoices.")
    assert many.endswith("use a narrower lookup]")
    assert len(many) < MAX_RESULT_CHARS + 100


async def test_llm_calls_do_not_block_the_event_loop(
    fake_server: FakeErp, erp: FakeSession, session_id: str
) -> None:
    ticked = threading.Event()

    class SlowLLM(FakeLLM):
        def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
            # Only a free event loop can set this while the model is "thinking".
            assert ticked.wait(timeout=10)
            return super().chat(*args, **kwargs)

    async def ticker() -> None:
        while not erp_started.is_set():
            await asyncio.sleep(0.01)
        ticked.set()

    erp_started = asyncio.Event()
    task = asyncio.create_task(ticker())
    asyncio.get_running_loop().call_later(0.2, erp_started.set)
    result = await run_agent(
        AgentKind.NAIVE,
        PROMPT,
        mcp_url=fake_server.url,
        session_id=session_id,
        llm=SlowLLM([calls(POST), "done"]),
        seed=0,
    )
    await task
    assert result.completed
