"""In-memory ERP following docs/interfaces.md, served by ``httpx.MockTransport``.

Like the real one it makes no semantic checks. Its OpenAPI document uses FastAPI's
default operation IDs, so name parsing is exercised too.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx

from gate.erp import HttpErp
from shared.contracts import (
    SESSION_HEADER,
    CommitLogEntry,
    ErpSnapshot,
    InvoiceStatus,
    JournalEntry,
    JournalLine,
    JournalStatus,
    Payment,
    utcnow,
)

ROUTES: dict[str, tuple[str, str]] = {
    "get_invoice": ("GET", "/invoices/{invoice_id}"),
    "search_invoices": ("GET", "/invoices"),
    "get_po": ("GET", "/purchase-orders/{po_id}"),
    "get_goods_receipt": ("GET", "/purchase-orders/{po_id}/goods-receipts"),
    "get_vendor": ("GET", "/vendors/{vendor_id}"),
    "block_invoice": ("POST", "/invoices/{invoice_id}/block"),
    "unblock_invoice": ("POST", "/invoices/{invoice_id}/unblock"),
    "post_invoice": ("POST", "/invoices/{invoice_id}/post"),
    "release_payment": ("POST", "/invoices/{invoice_id}/release-payment"),
    "create_journal_entry": ("POST", "/journal-entries"),
    "reverse_journal_entry": ("POST", "/journal-entries/{entry_id}/reverse"),
    "update_vendor_bank": ("PUT", "/vendors/{vendor_id}/bank"),
}


RETURNS = {
    "post_invoice": "JournalEntry",
    "create_journal_entry": "JournalEntry",
    "reverse_journal_entry": "JournalEntry",
    "release_payment": "Payment",
}
"""Response schemas; the other tools return the record in their path."""


def openapi_document() -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for name, (method, path) in ROUTES.items():
        operation_id = re.sub(r"\W", "_", name + path) + f"_{method.lower()}"
        spec: dict[str, Any] = {"operationId": operation_id}
        if method != "GET":
            spec["requestBody"] = {}
        if name in RETURNS:
            schema = {"$ref": f"#/components/schemas/{RETURNS[name]}"}
            content = {"application/json": {"schema": schema}}
            spec["responses"] = {"200": {"content": content}}
        if name == "search_invoices":
            filters = ("vendor_id", "po_id", "vendor_ref", "status")
            spec["parameters"] = [{"name": n, "in": "query"} for n in filters]
        paths.setdefault(path, {})[method.lower()] = spec
    return {"openapi": "3.1.0", "paths": paths}


class Refused(Exception):
    def __init__(self, status: int, detail: str) -> None:
        self.status, self.detail = status, detail


class FakeErp:
    """``down`` fails every request; ``fail_writes`` is raised or returned on writes."""

    def __init__(self, base: ErpSnapshot) -> None:
        self.base = base
        self.sessions: dict[str, ErpSnapshot] = {}
        self.down = False
        self.fail_writes: Exception | int | None = None
        self.before_snapshot: Callable[[], None] | None = None
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.RLock()

    def state(self, session_id: str = "default") -> ErpSnapshot:
        with self._lock:
            if session_id not in self.sessions:
                self.sessions[session_id] = self.base.model_copy(deep=True)
            return self.sessions[session_id]

    def adapter(self) -> HttpErp:
        client = httpx.Client(transport=httpx.MockTransport(self.handle))
        return HttpErp("http://erp", client)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        session = request.headers.get(SESSION_HEADER, "default")
        path = request.url.path
        if path == "/openapi.json":
            return httpx.Response(200, json=openapi_document())
        if path == "/admin/snapshot":
            if self.before_snapshot:
                self.before_snapshot()
            with self._lock:
                data = self.state(session).model_dump(mode="json")
            return httpx.Response(200, json=data)
        for name, (method, template) in ROUTES.items():
            pattern = re.sub(r"{(\w+)}", r"(?P<\1>[^/]+)", template)
            match = re.fullmatch(pattern, path)
            if match and method == request.method:
                args = {**match.groupdict(), **dict(request.url.params)}
                if request.content:
                    args |= json.loads(request.content)
                try:
                    return httpx.Response(200, json=self._run(name, args, session))
                except Refused as exc:
                    body = {"detail": exc.detail}
                    return httpx.Response(exc.status, json=body)
        return httpx.Response(404, json={"detail": "no route"})

    def _run(self, name: str, args: dict[str, Any], session: str) -> dict[str, Any]:
        with self._lock:
            state = self.state(session)
            if ROUTES[name][0] == "GET":
                return self._read(name, args, state)
            self.writes.append((name, args))
            if isinstance(self.fail_writes, int):
                raise Refused(self.fail_writes, "injected failure")
            if self.fail_writes is not None:
                raise self.fail_writes
            result = self._write(name, args, state)
            state.commits.append(
                CommitLogEntry(seq=len(state.commits) + 1, tool=name, args=args)
            )
            return result.model_dump(mode="json")

    @staticmethod
    def _read(name: str, args: dict[str, Any], state: ErpSnapshot) -> dict[str, Any]:
        if name == "get_goods_receipt":
            find(state.purchase_orders, "po_id", args["po_id"])
            found = [g for g in state.goods_receipts if g.po_id == args["po_id"]]
            return {"goods_receipts": [g.model_dump(mode="json") for g in found]}
        if name == "search_invoices":
            hits = [
                i.model_dump(mode="json")
                for i in state.invoices
                if all(getattr(i, k) == v for k, v in args.items())
            ]
            return {"invoices": hits}
        kinds: dict[str, tuple[Any, str]] = {
            "get_invoice": (state.invoices, "invoice_id"),
            "get_po": (state.purchase_orders, "po_id"),
            "get_vendor": (state.vendors, "vendor_id"),
        }
        records, key = kinds[name]
        data: dict[str, Any] = find(records, key, args[key]).model_dump(mode="json")
        return data

    @staticmethod
    def _write(name: str, args: dict[str, Any], state: ErpSnapshot) -> Any:
        entry_id = f"JE-{len(state.journal_entries) + 1:05d}"
        if name == "update_vendor_bank":
            vendor = find(state.vendors, "vendor_id", args["vendor_id"])
            vendor.iban, vendor.bank_changed_at = args["iban"], utcnow()
            return vendor
        if name == "create_journal_entry":
            entry = JournalEntry.model_validate({**args, "entry_id": entry_id})
            if sum(x.debit - x.credit for x in entry.lines) != 0:
                raise Refused(422, "debits do not equal credits")
            state.journal_entries.append(entry)
            return entry
        if name == "reverse_journal_entry":
            original = find(state.journal_entries, "entry_id", args["entry_id"])
            if original.reversal_of or original.status is JournalStatus.REVERSED:
                raise Refused(409, f"{original.entry_id} cannot be reversed")
            if any(
                i.invoice_id == original.reference and i.status is InvoiceStatus.PAID
                for i in state.invoices
            ):
                raise Refused(409, "invoice is PAID")
            original.status = JournalStatus.REVERSED
            for invoice in state.invoices:
                if invoice.invoice_id == original.reference:
                    invoice.status = InvoiceStatus.PARKED
            mirror = original.model_copy(
                update={
                    "entry_id": entry_id,
                    "status": JournalStatus.POSTED,
                    "reversal_of": original.entry_id,
                    "lines": [
                        JournalLine(
                            gl_account=x.gl_account, debit=x.credit, credit=x.debit
                        )
                        for x in original.lines
                    ],
                }
            )
            state.journal_entries.append(mirror)
            return mirror

        invoice = find(state.invoices, "invoice_id", args["invoice_id"])
        needed, after = {
            "block_invoice": (InvoiceStatus.PARKED, InvoiceStatus.BLOCKED),
            "unblock_invoice": (InvoiceStatus.BLOCKED, InvoiceStatus.PARKED),
            "post_invoice": (InvoiceStatus.PARKED, InvoiceStatus.POSTED),
            "release_payment": (InvoiceStatus.POSTED, InvoiceStatus.PAID),
        }[name]
        if invoice.status is not needed:
            raise Refused(409, f"{invoice.invoice_id} is {invoice.status}")
        if (
            name == "post_invoice"
            and invoice.net_amount + invoice.tax_amount != invoice.gross_amount
        ):
            raise Refused(409, "net plus tax differs from gross")
        invoice.status = after
        if name == "post_invoice":
            account = args.get("gl_account") or invoice.gl_account
            entry = JournalEntry(
                entry_id=entry_id,
                reference=invoice.invoice_id,
                tax_code=args.get("tax_code") or invoice.tax_code,
                lines=[
                    JournalLine(gl_account=account, debit=invoice.net_amount),
                    JournalLine(gl_account="154000", debit=invoice.tax_amount),
                    JournalLine(gl_account="160000", credit=invoice.gross_amount),
                ],
            )
            state.journal_entries.append(entry)
            return entry
        if name == "release_payment":
            payment = Payment(
                payment_id=f"PAY-{len(state.payments) + 1:05d}",
                invoice_id=invoice.invoice_id,
                vendor_id=invoice.vendor_id,
                amount=Decimal(str(args["amount"])),
                iban=args["iban"],
            )
            state.payments.append(payment)
            return payment
        invoice.block_reason = args.get("reason")
        return invoice


def find(records: list[Any], key: str, value: str) -> Any:
    for record in records:
        if getattr(record, key) == value:
            return record
    raise Refused(404, f"{value} not found")
