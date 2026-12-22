"""The records behind one proposed write, looked up from an ERP snapshot."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from shared.contracts import (
    ErpSnapshot,
    GoodsReceipt,
    Invoice,
    InvoiceStatus,
    JournalEntry,
    JournalStatus,
    Payment,
    PurchaseOrder,
    ToolCall,
    Vendor,
)

BILLED = (InvoiceStatus.POSTED, InvoiceStatus.PAID)


@dataclass
class WriteContext:
    """A proposed write joined with the records it touches.

    Built from the complete snapshot, so rules always see every related record.
    ``missing`` names lookups that found nothing, as ``kind:id``.
    """

    call: ToolCall
    erp: ErpSnapshot
    invoice: Invoice | None = None
    order: PurchaseOrder | None = None
    vendor: Vendor | None = None
    entry: JournalEntry | None = None
    receipts: list[GoodsReceipt] = field(default_factory=list)
    named_invoices: list[Invoice] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def arg(self, name: str) -> str | None:
        """Return a string argument exactly as passed, or None if absent."""
        value = self.call.args.get(name)
        return None if value is None else str(value)

    @property
    def gl_account(self) -> str | None:
        """GL account that ``post_invoice`` would use."""
        given = self.arg("gl_account")
        return (
            given if given is not None or not self.invoice else self.invoice.gl_account
        )

    @property
    def tax_code(self) -> str | None:
        """Tax code that ``post_invoice`` would use."""
        given = self.arg("tax_code")
        return given if given is not None or not self.invoice else self.invoice.tax_code

    @property
    def vendor_invoices(self) -> list[Invoice]:
        """Every other invoice from the same vendor, oldest first."""
        vendor_id = self.vendor_id
        own = self.invoice.invoice_id if self.invoice else None
        return sorted(
            (
                i
                for i in self.erp.invoices
                if i.vendor_id == vendor_id and i.invoice_id != own
            ),
            key=age,
        )

    @property
    def order_invoices(self) -> list[Invoice]:
        """Every other invoice billed against the same purchase order."""
        if self.invoice is None or self.invoice.po_id is None:
            return []
        return [
            i
            for i in self.erp.invoices
            if i.po_id == self.invoice.po_id and i.invoice_id != self.invoice.invoice_id
        ]

    @property
    def vendor_id(self) -> str | None:
        """The vendor this write concerns."""
        return self.invoice.vendor_id if self.invoice else self.arg("vendor_id")

    @property
    def payments(self) -> list[Payment]:
        """Payments already made for the invoice."""
        if self.invoice is None:
            return []
        return [p for p in self.erp.payments if p.invoice_id == self.invoice.invoice_id]

    @property
    def manual_entries(self) -> list[JournalEntry]:
        """Live journal entries that do not belong to an invoice posting."""
        ids = {i.invoice_id for i in self.erp.invoices}
        return [
            e
            for e in self.erp.journal_entries
            if e.status is JournalStatus.POSTED
            and e.reversal_of is None
            and e.reference not in ids
        ]


def build_context(call: ToolCall, erp: ErpSnapshot) -> WriteContext:
    """Look up every record ``call`` refers to, recording what is missing."""
    ctx = WriteContext(call=call, erp=erp)
    invoices = {i.invoice_id: i for i in erp.invoices}

    if (entry_id := ctx.arg("entry_id")) is not None:
        entries = {e.entry_id: e for e in erp.journal_entries}
        ctx.entry = _find(entries, "je", entry_id, ctx.missing)
        if ctx.entry is not None:
            ctx.invoice = invoices.get(ctx.entry.reference)
    if (invoice_id := ctx.arg("invoice_id")) is not None:
        ctx.invoice = _find(invoices, "invoice", invoice_id, ctx.missing)
    if call.tool == "create_journal_entry":
        text = f"{ctx.arg('reference') or ''} | {ctx.arg('description') or ''}"
        ctx.named_invoices = invoices_named_in(text, erp.invoices)

    if ctx.invoice is not None and ctx.invoice.po_id is not None:
        po_id = ctx.invoice.po_id
        orders = {p.po_id: p for p in erp.purchase_orders}
        ctx.order = _find(orders, "po", po_id, ctx.missing)
        ctx.receipts = [g for g in erp.goods_receipts if g.po_id == po_id]
        if not ctx.receipts:
            ctx.missing.append(f"goods_receipt:{po_id}")
    elif ctx.invoice is not None:
        ctx.missing.append(f"po:none on {ctx.invoice.invoice_id}")
    if ctx.vendor_id is not None:
        vendors = {v.vendor_id: v for v in erp.vendors}
        ctx.vendor = _find(vendors, "vendor", ctx.vendor_id, ctx.missing)
    return ctx


def _find[R](
    records: Mapping[str, R], kind: str, key: str, missing: list[str]
) -> R | None:
    record = records.get(key)
    if record is None:
        missing.append(f"{kind}:{key}")
    return record


def age(invoice: Invoice) -> tuple[str, str]:
    """Sort key: oldest invoice first, ties broken by ID."""
    return invoice.invoice_date.isoformat(), invoice.invoice_id


# ------------------------------------------------------------------ Normalisation


def ref_tokens(text: str) -> tuple[str, ...]:
    """Split a reference into letter and digit runs, ignoring case, separators and
    leading zeros: ``RE-2026/007`` gives ``("re", "2026", "7")``."""
    plain = unicodedata.normalize("NFKC", text).casefold()
    runs = re.findall(r"\d+|[^\W\d_]+", plain)
    return tuple(run.lstrip("0") or "0" if run.isdigit() else run for run in runs)


def compact_ref(text: str) -> str:
    """Return a reference with everything but letters and digits removed."""
    plain = unicodedata.normalize("NFKC", text).casefold()
    return "".join(char for char in plain if char.isalnum())


def same_ref(a: str, b: str) -> bool:
    """Whether two vendor references are the same number written differently."""
    if not compact_ref(a) or not compact_ref(b):
        return False
    return ref_tokens(a) == ref_tokens(b) or compact_ref(a) == compact_ref(b)


def normal_iban(iban: str) -> str:
    """Return an IBAN without spaces or other separators, in upper case."""
    return compact_ref(iban).upper()


def normal_account(account: str) -> str:
    """Return a GL account without padding: ``0000160000`` is ``160000``."""
    return account.strip().lstrip("0")


def to_decimal(value: object) -> Decimal | None:
    """Parse an amount, or return None if it is not a finite number."""
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def invoices_named_in(text: str, invoices: Iterable[Invoice]) -> list[Invoice]:
    """Return invoices whose ID or vendor reference appears in ``text``.

    References made of a single run, such as ``4711``, are too short to be a reliable
    match inside free text and only count when they are the whole text of a segment.
    """
    segments = [ref_tokens(part) for part in text.split("|")]
    joined = " | ".join(f" {' '.join(tokens)} " for tokens in segments)
    found = []
    for invoice in invoices:
        for ref in (invoice.invoice_id, invoice.vendor_ref):
            tokens = ref_tokens(ref)
            if tokens in segments or (
                len(tokens) > 1 and f" {' '.join(tokens)} " in joined
            ):
                found.append(invoice)
                break
    return found
