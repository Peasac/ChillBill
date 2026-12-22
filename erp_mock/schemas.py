"""Argument types and response wrappers shared by the REST and MCP surfaces."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from shared.contracts import Contract, GoodsReceipt, Invoice, JournalLine, Money

MAX_SESSION_ID_LENGTH = 200

NonEmpty = Annotated[str, Field(min_length=1)]
PositiveMoney = Annotated[Money, Field(gt=0)]


class GoodsReceiptList(Contract):
    """Every receipt for one purchase order."""

    goods_receipts: list[GoodsReceipt]


class InvoiceList(Contract):
    """Invoices matching a search."""

    invoices: list[Invoice]


class BlockInvoiceRequest(Contract):
    """Body of the block endpoint."""

    reason: NonEmpty


class PostInvoiceRequest(Contract):
    """Body of the post endpoint. Omitted values come from the invoice."""

    gl_account: str | None = None
    tax_code: str | None = None


class CreateJournalEntryRequest(Contract):
    """Body of the manual journal entry endpoint."""

    reference: NonEmpty
    description: str
    lines: list[JournalLine]


class ReverseJournalEntryRequest(Contract):
    """Body of the reversal endpoint."""

    reason: NonEmpty


class ReleasePaymentRequest(Contract):
    """Body of the payment endpoint."""

    amount: PositiveMoney
    iban: NonEmpty


class UpdateVendorBankRequest(Contract):
    """Body of the vendor bank endpoint."""

    iban: NonEmpty
    reason: NonEmpty
