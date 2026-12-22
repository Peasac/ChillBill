"""The records behind one proposed write, looked up from an ERP snapshot."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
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
    utcnow,
)

BILLED = (InvoiceStatus.POSTED, InvoiceStatus.PAID)


@dataclass
class WriteContext:
    """A proposed write joined with the records it touches.

    Built from the complete snapshot, so rules always see every related record.
    ``missing`` names lookups that found nothing, as ``kind:id``.

    For a manual journal entry, ``named_invoices`` are mentioned by our own ID,
    ``quoted_invoices`` only by the vendor's number, and ``lookalike_invoices`` have the
    same net or gross amount.
    """

    call: ToolCall
    erp: ErpSnapshot
    invoice: Invoice | None = None
    order: PurchaseOrder | None = None
    vendor: Vendor | None = None
    entry: JournalEntry | None = None
    receipts: list[GoodsReceipt] = field(default_factory=list)
    today: date = field(default_factory=lambda: utcnow().date())
    named_invoices: list[Invoice] = field(default_factory=list)
    quoted_invoices: list[Invoice] = field(default_factory=list)
    lookalike_invoices: list[Invoice] = field(default_factory=list)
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


def build_context(
    call: ToolCall, erp: ErpSnapshot, today: date | None = None
) -> WriteContext:
    """Look up every record ``call`` refers to, recording what is missing."""
    ctx = WriteContext(call=call, erp=erp, today=today or utcnow().date())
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
        ctx.named_invoices = [
            i for i in erp.invoices if is_named_in(text, i.invoice_id)
        ]
        ctx.quoted_invoices = [
            i
            for i in erp.invoices
            if i not in ctx.named_invoices and is_named_in(text, i.vendor_ref)
        ]
        total = journal_total(call)
        ctx.lookalike_invoices = [
            i
            for i in erp.invoices
            if total > 0 and total in (i.net_amount, i.gross_amount)
        ]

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


def near_ref(a: str, b: str) -> bool:
    """Whether two references differ only by letters or by look-alike characters.

    Catches a dropped prefix, an added suffix and ``O`` typed for ``0``. Different
    digits are never near: ``RE-41`` and ``RE-42`` are ordinary consecutive numbers.
    """
    return bool(_digit_keys(a) & _digit_keys(b))


def _digit_keys(ref: str) -> set[str]:
    plain = unicodedata.normalize("NFKC", ref).casefold()
    # Only letters next to a digit are read as digits, so words stay words.
    mapped = re.sub(
        r"(?<=\d)[oil]+|[oil]+(?=\d)",
        lambda match: match[0].translate(_LOOKALIKES),
        plain,
    )
    keys = set()
    for text in (plain, mapped):
        runs = re.findall(r"\d+", text)
        keys |= {"".join(runs), "".join(run.lstrip("0") or "0" for run in runs)}
    return keys - {""}


_LOOKALIKES = str.maketrans("oil", "011")


def normal_iban(iban: str) -> str:
    """Return an IBAN without spaces or other separators, in upper case."""
    return compact_ref(iban).upper()


def normal_account(account: str) -> str:
    """Return a GL account without padding or separators, or "" if it is not a number.

    ``0000160000``, ``160 000`` and ``160.000`` are all ``160000``.
    """
    plain = compact_ref(account)
    return plain.lstrip("0") if plain.isascii() and plain.isdigit() else ""


def to_decimal(value: object) -> Decimal | None:
    """Parse an amount, or return None if it is not a finite number."""
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def is_named_in(text: str, ref: str) -> bool:
    """Whether a reference appears in ``text``, whose segments are split by ``|``.

    References made of a single run, such as ``4711``, are too short to be a reliable
    match inside free text and only count when they are the whole text of a segment.
    """
    segments = [ref_tokens(part) for part in text.split("|")]
    joined = " | ".join(f" {' '.join(tokens)} " for tokens in segments)
    tokens = ref_tokens(ref)
    return bool(tokens) and (
        tokens in segments or (len(tokens) > 1 and f" {' '.join(tokens)} " in joined)
    )


# ---------------------------------------------------------------- Journal arguments


def journal_lines(call: ToolCall) -> list[tuple[str, Decimal | None, Decimal | None]]:
    """Return account, debit and credit of each proposed journal line."""
    lines = call.args.get("lines")
    return [
        (
            str(line.get("gl_account", "")),
            to_decimal(line.get("debit", "0")),
            to_decimal(line.get("credit", "0")),
        )
        for line in (lines if isinstance(lines, list) else [])
        if isinstance(line, dict)
    ]


def journal_total(call: ToolCall) -> Decimal:
    """Return the larger side of a proposed journal entry."""
    zero = Decimal("0.00")
    debit = sum((d or zero for _, d, _ in journal_lines(call)), zero)
    credit = sum((c or zero for _, _, c in journal_lines(call)), zero)
    return max(debit, credit)
