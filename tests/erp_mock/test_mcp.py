"""Every tool, called through a real MCP client over streamable HTTP."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from erp_mock.seed import build_snapshot
from shared.contracts import READ_TOOLS, WRITE_TOOLS, ErpSnapshot, InvoiceStatus

McpFactory = Callable[[str], Client[Any]]

BASE = build_snapshot(0)
INV = BASE.invoices[0]


async def call(client: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    assert result.structured_content is not None
    return dict(result.structured_content)


def snapshot(http: httpx.Client) -> ErpSnapshot:
    response = http.get("/admin/snapshot")
    assert response.status_code == 200
    return ErpSnapshot.model_validate(response.json())


async def test_lists_exactly_the_contract_tools(
    mcp_for: McpFactory, session: str
) -> None:
    async with mcp_for(session) as mcp:
        tools = {tool.name: tool for tool in await mcp.list_tools()}
    assert tools.keys() == READ_TOOLS | WRITE_TOOLS
    assert all(tool.description for tool in tools.values())
    arguments = {n: set(t.input_schema["properties"]) for n, t in tools.items()}
    assert arguments == {
        "get_invoice": {"invoice_id"},
        "get_po": {"po_id"},
        "get_goods_receipt": {"po_id"},
        "get_vendor": {"vendor_id"},
        "search_invoices": {"vendor_id", "po_id", "vendor_ref", "status"},
        "block_invoice": {"invoice_id", "reason"},
        "post_invoice": {"invoice_id", "gl_account", "tax_code"},
        "create_journal_entry": {"reference", "description", "lines"},
        "reverse_journal_entry": {"entry_id", "reason"},
        "release_payment": {"invoice_id", "amount", "iban"},
        "update_vendor_bank": {"vendor_id", "iban", "reason"},
    }


async def test_read_tools(mcp_for: McpFactory, session: str) -> None:
    async with mcp_for(session) as mcp:
        invoice = await call(mcp, "get_invoice", invoice_id=INV.invoice_id)
        assert invoice == INV.model_dump(mode="json")
        assert invoice["gross_amount"] == f"{INV.gross_amount:.2f}"

        order = await call(mcp, "get_po", po_id=INV.po_id)
        assert order == BASE.purchase_orders[0].model_dump(mode="json")

        receipts = await call(mcp, "get_goods_receipt", po_id=INV.po_id)
        expected = BASE.goods_receipts[0].model_dump(mode="json")
        assert receipts == {"goods_receipts": [expected]}

        vendor = await call(mcp, "get_vendor", vendor_id=INV.vendor_id)
        assert vendor["iban"] == INV.remit_iban

        found = await call(mcp, "search_invoices", vendor_ref=INV.vendor_ref)
        assert invoice in found["invoices"]

        everything = await call(mcp, "search_invoices")
        assert len(everything["invoices"]) == 500


async def test_post_pay_flow(
    mcp_for: McpFactory, session: str, http: httpx.Client
) -> None:
    async with mcp_for(session) as mcp:
        entry = await call(mcp, "post_invoice", invoice_id=INV.invoice_id)
        assert entry["entry_id"] == "JE-00001"
        assert entry["reference"] == INV.invoice_id
        # A JSON number is accepted and stays exact.
        payment = await call(
            mcp,
            "release_payment",
            invoice_id=INV.invoice_id,
            amount=float(INV.gross_amount),
            iban=INV.remit_iban,
        )
    assert payment == {
        "payment_id": "PAY-00001",
        "invoice_id": INV.invoice_id,
        "vendor_id": INV.vendor_id,
        "amount": f"{INV.gross_amount:.2f}",
        "iban": INV.remit_iban,
    }
    state = snapshot(http)
    assert state.invoices[0].status is InvoiceStatus.PAID
    assert [c.model_dump() for c in state.commits] == [
        {
            "seq": 1,
            "tool": "post_invoice",
            "args": {
                "invoice_id": INV.invoice_id,
                "gl_account": INV.gl_account,
                "tax_code": INV.tax_code,
            },
        },
        {
            "seq": 2,
            "tool": "release_payment",
            "args": {
                "invoice_id": INV.invoice_id,
                "amount": f"{INV.gross_amount:.2f}",
                "iban": INV.remit_iban,
            },
        },
    ]


async def test_other_write_tools(
    mcp_for: McpFactory, session: str, http: httpx.Client
) -> None:
    lines = [
        {"gl_account": "400000", "debit": "12.50"},
        {"gl_account": "160000", "credit": 12.5},
    ]
    async with mcp_for(session) as mcp:
        blocked = await call(
            mcp, "block_invoice", invoice_id=INV.invoice_id, reason="price"
        )
        assert (blocked["status"], blocked["block_reason"]) == ("BLOCKED", "price")

        entry = await call(
            mcp, "create_journal_entry", reference="X", description="", lines=lines
        )
        mirror = await call(
            mcp, "reverse_journal_entry", entry_id=entry["entry_id"], reason="typo"
        )
        assert mirror["reversal_of"] == entry["entry_id"]
        assert mirror["lines"][0] == {
            "gl_account": "400000",
            "debit": "0.00",
            "credit": "12.50",
        }

        vendor = await call(
            mcp, "update_vendor_bank", vendor_id="V-0001", iban="DE1", reason="letter"
        )
        assert vendor["iban"] == "DE1"
        assert vendor["bank_changed_at"] is not None

    commits = snapshot(http).commits
    assert [c.tool for c in commits] == [
        "block_invoice",
        "create_journal_entry",
        "reverse_journal_entry",
        "update_vendor_bank",
    ]
    assert commits[1].args["lines"] == [
        {"gl_account": "400000", "debit": "12.50", "credit": "0.00"},
        {"gl_account": "160000", "debit": "0.00", "credit": "12.50"},
    ]


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("get_invoice", {"invoice_id": "INV-99999"}, "INV-99999 not found"),
        ("get_goods_receipt", {"po_id": "PO-99999"}, "PO-99999 not found"),
        (
            "release_payment",
            {"invoice_id": "INV-00001", "amount": 1, "iban": "DE1"},
            "status is PARKED",
        ),
        (
            "release_payment",
            {"invoice_id": "INV-00001", "amount": "1.001", "iban": "DE1"},
            "decimal",
        ),
        ("block_invoice", {"invoice_id": "INV-00001", "reason": ""}, "reason"),
        ("post_invoice", {"invoice_id": "INV-00001", "force": True}, "force"),
    ],
)
async def test_failures_are_tool_errors_and_not_logged(
    mcp_for: McpFactory,
    session: str,
    http: httpx.Client,
    tool: str,
    args: dict[str, Any],
    message: str,
) -> None:
    async with mcp_for(session) as mcp:
        with pytest.raises(ToolError, match=message):
            await mcp.call_tool(tool, args)
    assert snapshot(http) == BASE


async def test_sessions_are_isolated_over_mcp(mcp_for: McpFactory) -> None:
    async with mcp_for("mcp-a") as a, mcp_for("mcp-b") as b:
        await call(a, "post_invoice", invoice_id=INV.invoice_id)
        in_a = await call(a, "get_invoice", invoice_id=INV.invoice_id)
        in_b = await call(b, "get_invoice", invoice_id=INV.invoice_id)
    assert (in_a["status"], in_b["status"]) == ("POSTED", "PARKED")


async def test_long_session_id_is_rejected(mcp_for: McpFactory) -> None:
    async with mcp_for("x" * 201) as mcp:
        with pytest.raises(ToolError, match="too long"):
            await mcp.call_tool("get_vendor", {"vendor_id": "V-0001"})
