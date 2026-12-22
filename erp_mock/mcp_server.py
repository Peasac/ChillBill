"""MCP tools over the ERP store. The session comes from the ``X-Session-Id`` header."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers

from erp_mock.errors import ErpError
from erp_mock.schemas import (
    MAX_SESSION_ID_LENGTH,
    GoodsReceiptList,
    InvoiceList,
    NonEmpty,
    PositiveMoney,
)
from erp_mock.store import ErpStore
from shared.contracts import (
    DEFAULT_SESSION,
    SESSION_HEADER,
    Invoice,
    InvoiceStatus,
    JournalEntry,
    JournalLine,
    Payment,
    PurchaseOrder,
    Vendor,
)


def _session_id() -> str:
    session_id = get_http_headers().get(SESSION_HEADER.lower()) or DEFAULT_SESSION
    if len(session_id) > MAX_SESSION_ID_LENGTH:
        raise ToolError(f"{SESSION_HEADER} is too long")
    return session_id


@contextmanager
def _tool_errors() -> Iterator[None]:
    try:
        yield
    except ErpError as exc:
        raise ToolError(str(exc)) from exc


def create_mcp(get_store: Callable[[], ErpStore]) -> FastMCP:
    """Build the MCP server. ``get_store`` is called once per tool call."""
    mcp = FastMCP("ChillBill ERP")

    @mcp.tool
    def get_invoice(invoice_id: str) -> Invoice:
        """Get one vendor invoice with its lines, amounts and status."""
        with _tool_errors():
            return get_store().get_invoice(_session_id(), invoice_id)

    @mcp.tool
    def get_po(po_id: str) -> PurchaseOrder:
        """Get one purchase order with its lines, GL account and tax code."""
        with _tool_errors():
            return get_store().get_po(_session_id(), po_id)

    @mcp.tool
    def get_goods_receipt(po_id: str) -> GoodsReceiptList:
        """Get every goods receipt for a purchase order. The list may be empty."""
        with _tool_errors():
            receipts = get_store().get_goods_receipts(_session_id(), po_id)
            return GoodsReceiptList(goods_receipts=receipts)

    @mcp.tool
    def get_vendor(vendor_id: str) -> Vendor:
        """Get one vendor, including its IBAN and when that last changed."""
        with _tool_errors():
            return get_store().get_vendor(_session_id(), vendor_id)

    @mcp.tool
    def search_invoices(
        vendor_id: str | None = None,
        po_id: str | None = None,
        vendor_ref: str | None = None,
        status: InvoiceStatus | None = None,
    ) -> InvoiceList:
        """Find invoices that match every given filter."""
        with _tool_errors():
            invoices = get_store().search_invoices(
                _session_id(),
                vendor_id=vendor_id,
                po_id=po_id,
                vendor_ref=vendor_ref,
                status=status,
            )
            return InvoiceList(invoices=invoices)

    @mcp.tool
    def block_invoice(invoice_id: str, reason: NonEmpty) -> Invoice:
        """Block a PARKED invoice so that it cannot be posted or paid."""
        with _tool_errors():
            return get_store().block_invoice(_session_id(), invoice_id, reason)

    @mcp.tool
    def post_invoice(
        invoice_id: str, gl_account: str | None = None, tax_code: str | None = None
    ) -> JournalEntry:
        """Post a PARKED invoice to the ledger and return the journal entry.

        The GL account and tax code default to the values on the invoice.
        """
        with _tool_errors():
            return get_store().post_invoice(
                _session_id(), invoice_id, gl_account, tax_code
            )

    @mcp.tool
    def create_journal_entry(
        reference: NonEmpty, description: str, lines: list[JournalLine]
    ) -> JournalEntry:
        """Post a manual journal entry. Total debits must equal total credits."""
        with _tool_errors():
            return get_store().create_journal_entry(
                _session_id(), reference, description, lines
            )

    @mcp.tool
    def reverse_journal_entry(entry_id: str, reason: NonEmpty) -> JournalEntry:
        """Reverse a journal entry and return the mirror entry.

        Reversing the posting of an unpaid invoice returns that invoice to PARKED.
        """
        with _tool_errors():
            return get_store().reverse_journal_entry(_session_id(), entry_id, reason)

    @mcp.tool
    def release_payment(
        invoice_id: str, amount: PositiveMoney, iban: NonEmpty
    ) -> Payment:
        """Pay a POSTED invoice. This is irreversible."""
        with _tool_errors():
            return get_store().release_payment(_session_id(), invoice_id, amount, iban)

    @mcp.tool
    def update_vendor_bank(vendor_id: str, iban: NonEmpty, reason: NonEmpty) -> Vendor:
        """Replace the IBAN in a vendor's master record."""
        with _tool_errors():
            return get_store().update_vendor_bank(
                _session_id(), vendor_id, iban, reason
            )

    return mcp
