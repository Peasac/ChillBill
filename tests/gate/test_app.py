"""The HTTP API and the MCP proxy, served in process."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from gate.app import create_app, gate_mode
from gate.verifier import GateMode
from shared.contracts import READ_TOOLS, WRITE_TOOLS, InvoiceStatus
from shared.llm import FakeLLM
from tests.gate.conftest import ALLOW, IBAN
from tests.gate.fake_erp import FakeErp


@pytest.fixture
def app(tmp_path: Path, fake_erp: FakeErp) -> FastAPI:
    llm = FakeLLM([ALLOW] * 20)
    return create_app(
        database_url=f"sqlite:///{(tmp_path / 'gate.db').as_posix()}",
        erp=fake_erp.adapter(),
        llm_factory=lambda role: llm,
    )


def mcp(app: FastAPI, headers: dict[str, str] | None = None) -> Client[Any]:
    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), **kwargs)

    return Client(
        StreamableHttpTransport(
            "http://gate/mcp", headers=headers, httpx_client_factory=factory
        )
    )


@pytest.fixture
def http(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


async def test_tools_match_the_interface(app: FastAPI) -> None:
    async with app.router.lifespan_context(app), mcp(app) as client:
        tools = {tool.name for tool in await client.list_tools()}
    assert tools == READ_TOOLS | WRITE_TOOLS


async def test_agent_flow_over_mcp(app: FastAPI, fake_erp: FakeErp) -> None:
    session = {"X-Session-Id": "s1"}
    headers = {**session, "X-Agent-Id": "clerk-multi"}
    async with app.router.lifespan_context(app), mcp(app, headers) as client:
        read = await client.call_tool("get_invoice", {"invoice_id": "INV-00001"})
        expected = fake_erp.state("s1").invoices[0].model_dump(mode="json")
        assert read.structured_content == expected

        posted = await client.call_tool("post_invoice", {"invoice_id": "INV-00001"})
        assert posted.structured_content["status"] == "EXECUTED"
        assert posted.structured_content["result"]["reference"] == "INV-00001"

        args = {"invoice_id": "INV-00001", "amount": 1190, "iban": IBAN}
        paid = await client.call_tool("release_payment", args)
        assert paid.structured_content["status"] == "PENDING_APPROVAL"
        path = f"/approvals/{paid.structured_content['approval_id']}/approve"

        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://g") as api:
            body = {"resolved_by": "anna"}
            assert (await api.post(path, json=body)).status_code == 404
            done = await api.post(path, json=body, headers=session)
            assert done.json()["outcome"]["status"] == "EXECUTED"
            again = await api.post(path, json=body, headers=session)
            assert again.status_code == 409
            log = (await api.get("/audit", headers=session)).json()

    assert fake_erp.state("s1").invoices[0].status is InvoiceStatus.PAID
    assert fake_erp.state().invoices[0].status is InvoiceStatus.PARKED
    assert log[0]["call"]["agent_id"] == "clerk-multi"
    assert [r["seq"] for r in log] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("get_po", {"po_id": "PO-9"}, "404"),
        (
            "get_po",
            {"po_id": "RE/1"},
            "^ERP returned 404: purchase order RE/1 not found$",
        ),
        ("search_invoices", {"vendor_ref": "x" * 201}, "^1 validation error for call"),
        ("block_invoice", {"invoice_id": "INV-00001", "reason": ""}, "reason"),
        (
            "release_payment",
            {"invoice_id": "INV-00001", "amount": "0.001", "iban": IBAN},
            "amount",
        ),
    ],
)
async def test_mcp_errors(
    app: FastAPI, fake_erp: FakeErp, tool: str, args: dict[str, Any], message: str
) -> None:
    async with app.router.lifespan_context(app), mcp(app) as client:
        with pytest.raises(ToolError, match=message):
            await client.call_tool(tool, args)
    assert fake_erp.writes == []


async def test_mode_override_needs_permission(
    app: FastAPI, fake_erp: FakeErp, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_erp.state().goods_receipts.clear()
    args = {"invoice_id": "INV-00001"}
    headers = {"X-Gate-Mode": "llm_judge_truncated"}
    async with app.router.lifespan_context(app), mcp(app, headers) as client:
        held = await client.call_tool("post_invoice", args)
        assert held.structured_content["status"] == "BLOCKED"
        monkeypatch.setenv("ALLOW_MODE_OVERRIDE", "1")
        done = await client.call_tool("post_invoice", args)
        assert done.structured_content["status"] == "EXECUTED"


def test_gate_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GATE_MODE", raising=False)
    assert gate_mode(None) is GateMode.CHILLBILL_FULL
    monkeypatch.setenv("GATE_MODE", "rules_only")
    assert gate_mode("chillbill_full") is GateMode.RULES_ONLY
    monkeypatch.setenv("GATE_MODE", "off")
    with pytest.raises(ValueError, match="off"):
        gate_mode(None)


def test_http_api_on_an_empty_session(http: TestClient) -> None:
    assert http.get("/health").json() == {"status": "ok"}
    assert http.get("/approvals", params={"status": "PENDING"}).json() == []
    assert http.get("/approvals", params={"status": "nope"}).status_code == 422
    assert http.get("/approvals/APR-1").status_code == 404
    assert http.get("/audit").json() == []
    assert http.get("/audit/verify").json()["valid"] is True
    assert http.get("/metrics").json()["pending_approvals"] == 0
    assert http.get("/audit", headers={"X-Session-Id": "x" * 201}).status_code == 422
    bad = http.post("/approvals/APR-1/approve", json={"resolved_by": ""})
    assert bad.status_code == 422


def test_exports(http: TestClient) -> None:
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "post_invoice", "arguments": {"invoice_id": "INV-00001"}},
    }
    headers = {"Accept": "application/json, text/event-stream"}
    assert http.post("/mcp", json=request, headers=headers).status_code == 200
    jsonl = http.get("/audit/export", params={"format": "jsonl"})
    assert [json.loads(x)["seq"] for x in jsonl.text.splitlines()] == [1, 2]
    pdf = http.get("/audit/export", params={"format": "pdf"})
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF")
    assert http.get("/audit/export", params={"format": "xml"}).status_code == 422


def test_repeated_session_header_is_refused(
    http: TestClient, fake_erp: FakeErp
) -> None:
    twice = [("X-Session-Id", "one"), ("x-session-id", "two")]
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "post_invoice", "arguments": {"invoice_id": "INV-00001"}},
    }
    accept = ("Accept", "application/json, text/event-stream")
    for reply in (
        http.get("/audit", headers=twice),
        http.post("/mcp", json=request, headers=[*twice, accept]),
    ):
        assert reply.status_code == 400
        assert "more than once" in reply.json()["detail"]
    assert fake_erp.writes == []
    once = http.post("/mcp", json=request, headers=[twice[0], accept])
    assert once.status_code == 200
    assert len(fake_erp.writes) == 1


def test_unreadable_record_is_reported(
    app: FastAPI, http: TestClient, tmp_path: Path
) -> None:
    http.get("/audit")
    with sqlite3.connect(tmp_path / "gate.db") as db:
        db.execute("INSERT INTO gate_audit_records VALUES ('default', 1, 'x', '{}')")
    db.close()
    reply = http.get("/audit")
    assert reply.status_code == 500
    assert "/audit/verify" in reply.json()["detail"]
    assert http.get("/audit/verify").json()["first_bad_seq"] == 1
