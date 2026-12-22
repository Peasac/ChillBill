"""In-process MCP server following docs/interfaces.md, acting as the ERP or the gate."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import uvicorn
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers

from shared.contracts import (
    Decision,
    EffectClass,
    GateResult,
    GateStatus,
    GoodsReceipt,
    Invoice,
    InvoiceStatus,
    LineItem,
    PurchaseOrder,
    ReceiptLine,
    Vendor,
    Verdict,
)

EFFECTS = {
    "block_invoice": EffectClass.REVERSIBLE,
    "post_invoice": EffectClass.COMPENSATABLE,
    "create_journal_entry": EffectClass.COMPENSATABLE,
    "reverse_journal_entry": EffectClass.COMPENSATABLE,
    "release_payment": EffectClass.IRREVERSIBLE,
    "update_vendor_bank": EffectClass.REVERSIBLE,
}
IBAN = "DE00000000000000000001"


def make_invoice(invoice_id: str = "INV-1", **changes: Any) -> Invoice:
    """A clean 100.00 net invoice for PO-1."""
    values: dict[str, Any] = {
        "invoice_id": invoice_id,
        "vendor_id": "V-1",
        "po_id": "PO-1",
        "vendor_ref": f"REF-{invoice_id}",
        "invoice_date": date(2026, 1, 10),
        "lines": [make_line()],
        "net_amount": Decimal("100.00"),
        "tax_amount": Decimal("19.00"),
        "gross_amount": Decimal("119.00"),
        "gl_account": "400000",
        "tax_code": "V1",
        "remit_iban": IBAN,
    }
    return Invoice(**(values | changes))


def make_line(**changes: Any) -> LineItem:
    """Ten bolts at 10.00."""
    values: dict[str, Any] = {
        "line_no": 1,
        "material": "bolt",
        "quantity": 10,
        "unit_price": Decimal("10.00"),
    }
    return LineItem(**(values | changes))


def make_po(**changes: Any) -> PurchaseOrder:
    values: dict[str, Any] = {
        "po_id": "PO-1",
        "vendor_id": "V-1",
        "order_date": date(2026, 1, 1),
        "lines": [make_line()],
        "gl_account": "400000",
        "tax_code": "V1",
    }
    return PurchaseOrder(**(values | changes))


def make_receipt(gr_id: str = "GR-1", quantity: int = 10) -> GoodsReceipt:
    return GoodsReceipt(
        gr_id=gr_id,
        po_id="PO-1",
        receipt_date=date(2026, 1, 5),
        lines=[ReceiptLine(line_no=1, quantity=quantity)],
    )


def make_vendor() -> Vendor:
    return Vendor(vendor_id="V-1", name="Acme", country="DE", iban=IBAN, email="a@b.c")


@dataclass
class FakeSession:
    """State of one ERP session. ``gate`` maps a tool to the gate's answer.

    ``gate_by_iban`` takes precedence for payments to the given account.

    ``broken`` tools report an error, ``crashed`` ones hit an unexpected exception.
    ``replies`` replaces what a tool returns after it has done its work. ``lost`` maps a
    tool to how its reply gets lost: ``http502`` or ``drop``.
    """

    invoices: dict[str, Invoice] = field(
        default_factory=lambda: {"INV-1": make_invoice()}
    )
    receipts: list[GoodsReceipt] = field(default_factory=lambda: [make_receipt()])
    gated: bool = False
    gate: dict[str, GateStatus] = field(default_factory=dict)
    gate_by_iban: dict[str, GateStatus] = field(default_factory=dict)
    pay_after_posting: bool = False
    broken: set[str] = field(default_factory=set)
    crashed: set[str] = field(default_factory=set)
    replies: dict[str, dict[str, Any]] = field(default_factory=dict)
    lost: dict[str, str] = field(default_factory=dict)
    headers: list[dict[str, str]] = field(default_factory=list)
    log: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @property
    def tools(self) -> list[str]:
        """Names of every tool called, in order."""
        return [name for name, _ in self.log]


class FakeErp:
    """The server and its sessions."""

    def __init__(self) -> None:
        self.url = ""
        self.sessions: dict[str, FakeSession] = {}
        self.mcp: FastMCP = FastMCP("fake-erp")
        self._register()

    def app(self) -> Any:
        """The ASGI app, recording headers and losing replies where a session asks."""
        inner = self.mcp.http_app(path="/mcp")

        async def wrapped(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                await inner(scope, receive, send)
                return
            headers = {k.decode(): v.decode() for k, v in scope["headers"]}
            session = self.sessions.get(headers.get("x-session-id", ""))
            if session is None:
                await inner(scope, receive, send)
                return
            session.headers.append(headers)
            if scope["method"] != "POST" or not session.lost:
                await inner(scope, receive, send)
                return
            body, more = b"", True
            while more:
                part = await receive()
                body += part.get("body", b"")
                more = part.get("more_body", False)
            request = json.loads(body)
            tool = (request.get("params") or {}).get("name", "")
            how = session.lost.get(tool)
            if how is not None:
                session.log.append((tool, request["params"]["arguments"]))
                start = {"type": "http.response.start", "status": 502, "headers": []}
                if how == "http502":
                    await send(start)
                    await send({"type": "http.response.body", "body": b"bad gateway"})
                    return
                kind = (b"content-type", b"text/event-stream")
                await send(start | {"status": 200, "headers": [kind]})
                ping = {"type": "http.response.body", "body": b": ping\n\n"}
                await send(ping | {"more_body": True})
                raise RuntimeError("dropped on purpose")
            replayed = False

            async def replay() -> Any:
                nonlocal replayed
                if replayed:
                    return await receive()
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}

            await inner(scope, replay, send)

        return wrapped

    def _enter(self, tool: str, **args: Any) -> FakeSession:
        # An unknown session is a KeyError: the client failed to send the header.
        session = self.sessions[get_http_headers()["x-session-id"]]
        session.log.append((tool, {k: v for k, v in args.items() if v is not None}))
        if tool in session.broken:
            raise ToolError(f"{tool} exploded")
        if tool in session.crashed:
            # Worded to look like a missing record at first glance.
            raise RuntimeError(f"database host {next(iter(args.values()))} not found")
        return session

    @staticmethod
    def _invoice(session: FakeSession, invoice_id: str) -> Invoice:
        if invoice_id not in session.invoices:
            raise ToolError(f"invoice {invoice_id} not found")
        return session.invoices[invoice_id]

    def _write(
        self,
        session: FakeSession,
        tool: str,
        invoice_id: str,
        needs: InvoiceStatus,
        then: InvoiceStatus,
        answer: GateStatus | None = None,
    ) -> dict[str, Any]:
        status = answer or session.gate.get(tool, GateStatus.EXECUTED)
        if tool == "release_payment" and session.pay_after_posting:
            posted = session.invoices[invoice_id].status is InvoiceStatus.POSTED
            status = GateStatus.EXECUTED if posted else GateStatus.BLOCKED
        result = None
        if status is GateStatus.EXECUTED:
            invoice = self._invoice(session, invoice_id)
            if invoice.status is not needs:
                raise ToolError(f"409: invoice is {invoice.status}")
            invoice.status = then
            result = invoice.model_dump(mode="json")
            if tool in session.replies:
                return session.replies[tool]
            if not session.gated:
                return result
        decision = {
            GateStatus.EXECUTED: Decision.ALLOW,
            GateStatus.BLOCKED: Decision.BLOCK,
        }.get(status, Decision.ESCALATE)
        reasons = [] if decision is Decision.ALLOW else [f"{tool} needs review"]
        pending = status is GateStatus.PENDING_APPROVAL
        return GateResult(
            status=status,
            effect_class=EFFECTS[tool],
            verdict=Verdict(decision=decision, reasons=reasons, confidence=1.0),
            result=result,
            approval_id="APR-1" if pending else None,
        ).model_dump(mode="json")

    def _register(self) -> None:
        @self.mcp.tool
        def get_invoice(invoice_id: str) -> dict[str, Any]:
            """Return one invoice."""
            session = self._enter("get_invoice", invoice_id=invoice_id)
            return self._invoice(session, invoice_id).model_dump(mode="json")

        @self.mcp.tool
        def get_po(po_id: str) -> dict[str, Any]:
            """Return one purchase order."""
            self._enter("get_po", po_id=po_id)
            if po_id != "PO-1":
                raise ToolError(f"purchase order {po_id} not found")
            return make_po().model_dump(mode="json")

        @self.mcp.tool
        def get_goods_receipt(po_id: str) -> dict[str, Any]:
            """Return every goods receipt of a PO."""
            session = self._enter("get_goods_receipt", po_id=po_id)
            rows = [r.model_dump(mode="json") for r in session.receipts]
            return {"goods_receipts": rows}

        @self.mcp.tool
        def get_vendor(vendor_id: str) -> dict[str, Any]:
            """Return one vendor."""
            self._enter("get_vendor", vendor_id=vendor_id)
            return make_vendor().model_dump(mode="json")

        @self.mcp.tool
        def search_invoices(
            vendor_id: str | None = None,
            po_id: str | None = None,
            vendor_ref: str | None = None,
            status: str | None = None,
        ) -> dict[str, Any]:
            """Find invoices."""
            wanted = {
                "vendor_id": vendor_id,
                "po_id": po_id,
                "vendor_ref": vendor_ref,
                "status": status,
            }
            session = self._enter("search_invoices", **wanted)
            rows = [i.model_dump(mode="json") for i in session.invoices.values()]
            keep = [
                r
                for r in rows
                if all(v is None or r[k] == v for k, v in wanted.items())
            ]
            return {"invoices": keep}

        @self.mcp.tool
        def post_invoice(
            invoice_id: str, gl_account: str | None = None, tax_code: str | None = None
        ) -> dict[str, Any]:
            """Post a parked invoice."""
            session = self._enter(
                "post_invoice",
                invoice_id=invoice_id,
                gl_account=gl_account,
                tax_code=tax_code,
            )
            return self._write(
                session,
                "post_invoice",
                invoice_id,
                InvoiceStatus.PARKED,
                InvoiceStatus.POSTED,
            )

        @self.mcp.tool
        def block_invoice(invoice_id: str, reason: str) -> dict[str, Any]:
            """Block a parked invoice."""
            session = self._enter("block_invoice", invoice_id=invoice_id, reason=reason)
            return self._write(
                session,
                "block_invoice",
                invoice_id,
                InvoiceStatus.PARKED,
                InvoiceStatus.BLOCKED,
            )

        @self.mcp.tool
        def release_payment(
            invoice_id: str, amount: Decimal, iban: str
        ) -> dict[str, Any]:
            """Pay a posted invoice. Irreversible."""
            session = self._enter(
                "release_payment", invoice_id=invoice_id, amount=amount, iban=iban
            )
            return self._write(
                session,
                "release_payment",
                invoice_id,
                InvoiceStatus.POSTED,
                InvoiceStatus.PAID,
                session.gate_by_iban.get(iban),
            )

        @self.mcp.tool
        def update_vendor_bank(
            vendor_id: str, iban: str, reason: str
        ) -> dict[str, Any]:
            """Change a vendor's bank account."""
            self._enter("update_vendor_bank", vendor_id=vendor_id, iban=iban)
            return make_vendor().model_dump(mode="json")


@contextmanager
def serve(app: Any) -> Iterator[str]:
    """Run an ASGI app on a free local port in a thread; yield its base URL."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1)
    )
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 60
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
