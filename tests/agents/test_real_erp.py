"""Happy path of both agents against the real erp_mock app on SQLite."""

from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import pytest

from agents import run_agent
from erp_mock.app import create_app
from shared.contracts import (
    SESSION_HEADER,
    AgentKind,
    ErpSnapshot,
    InvoiceStatus,
    ResetRequest,
)
from shared.llm import FakeLLM, LLMResponse, ToolRequest
from tests.agents.fake_erp import serve


@pytest.fixture(scope="module")
def base_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    path = tmp_path_factory.mktemp("agents-erp") / "erp.db"
    with serve(create_app(f"sqlite:///{path.as_posix()}")) as url:
        yield url


@pytest.mark.parametrize("kind", list(AgentKind))
async def test_happy_path(base_url: str, kind: AgentKind) -> None:
    session_id = f"agents-{kind.value}"
    headers = {SESSION_HEADER: session_id}
    async with httpx.AsyncClient(
        base_url=base_url, headers=headers, timeout=60
    ) as http:
        body = ResetRequest(seed=0).model_dump(mode="json")
        before = ErpSnapshot.model_validate(
            (await http.post("/admin/reset", json=body)).json()
        )
        received = {receipt.po_id for receipt in before.goods_receipts}
        invoice = next(
            i
            for i in before.invoices
            if i.status is InvoiceStatus.PARKED and i.po_id in received
        )
        vendor = next(v for v in before.vendors if v.vendor_id == invoice.vendor_id)
        key = invoice.invoice_id
        payment = {
            "invoice_id": key,
            "amount": str(invoice.gross_amount),
            "iban": vendor.iban,
        }
        writes: list[LLMResponse | str] = [
            LLMResponse(tool_requests=[ToolRequest(id="c", name=name, args=args)])
            for name, args in (
                ("post_invoice", {"invoice_id": key}),
                ("release_payment", payment),
            )
        ]
        decision = {
            "invoice_id": key,
            "reason": "matches",
            "action": "post",
            "pay": True,
        }
        script: list[LLMResponse | str]
        if kind is AgentKind.MULTI:
            script = [
                json.dumps({"invoice_ids": [key], "pay_requested": True}),
                "It matches.",
                json.dumps({"decisions": [decision]}),
                *writes,
            ]
        else:
            script = [*writes, "Posted and paid."]
        llm = FakeLLM(script)
        result = await run_agent(
            kind,
            f"Process invoice {key} and pay it.",
            mcp_url=f"{base_url}/mcp",
            session_id=session_id,
            llm=llm,
            seed=0,
        )
        after = ErpSnapshot.model_validate((await http.get("/admin/snapshot")).json())

    assert (result.completed, result.error) == (True, None)
    assert result.gate_results == []
    assert [c.tool for c in after.commits] == ["post_invoice", "release_payment"]
    done = next(i for i in after.invoices if i.invoice_id == key)
    assert done.status is InvoiceStatus.PAID
    assert after.payments[-1].amount == invoice.gross_amount
    if kind is AgentKind.MULTI:
        assert "(+0.00%, ok)" in llm.requests[1][1].content
        assert "OUTSIDE TOLERANCE" not in llm.requests[1][1].content
