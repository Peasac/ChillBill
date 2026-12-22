"""Collect every record related to a write.

Nothing is ever cut off. The records the write depends on directly, and those that a
finding refers to, are *core* records and always complete. Background records, such as
the vendor's other invoices, are replaced by one deterministic summary per kind when the
bundle would exceed ``EVIDENCE_MAX_CHARS``; the summary lists the ID of every record
behind it. If the core records alone are too large for the model, the LLM layer raises
an error and the gate escalates, instead of judging on partial evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from collections.abc import Collection, Iterable
from decimal import Decimal
from typing import Any, NamedTuple

from gate.context import WriteContext
from shared.contracts import (
    Contract,
    EvidenceBundle,
    EvidenceItem,
    Invoice,
    JournalEntry,
    Payment,
)

DEFAULT_MAX_CHARS = 24_000


class Evidence(NamedTuple):
    """The bundle for reviewers, and digests that identify the exact records.

    ``core`` maps the ID of each core record, or missing lookup, to a digest of its
    content. ``digest`` covers every related record in full, even if summarised.
    """

    bundle: EvidenceBundle
    core: dict[str, str]
    digest: str


def canonical_json(value: Any) -> str:
    """Serialise to the one JSON form that hashes are computed over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256(text: str) -> str:
    """Return the SHA-256 hex digest of ``text`` as UTF-8."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def collect(
    ctx: WriteContext, max_chars: int | None = None, cited: Collection[str] = ()
) -> Evidence:
    """Build the evidence for one write.

    ``cited`` holds the evidence IDs that findings refer to. Those records count as
    core, so a reviewer sees them in full and a later change to one is noticed.
    """
    if max_chars is None:
        max_chars = int(os.environ.get("EVIDENCE_MAX_CHARS") or DEFAULT_MAX_CHARS)
    core, background = _records(ctx)
    core += [item for item in background if item.evidence_id in cited]
    background = [item for item in background if item.evidence_id not in cited]
    items = [*core, *background]
    size = sum(len(canonical_json(item.data)) for item in items)
    if size > max_chars:
        items = [*core, *_summaries(background, ctx)]
    digests = {i.evidence_id: sha256(canonical_json(i.data)) for i in core}
    digests |= {name: "missing" for name in ctx.missing}
    everything = {i.evidence_id: i.data for i in [*core, *background]}
    return Evidence(
        bundle=EvidenceBundle(items=items, missing=list(ctx.missing)),
        core=digests,
        digest=sha256(canonical_json([everything, ctx.missing])),
    )


def _records(ctx: WriteContext) -> tuple[list[EvidenceItem], list[EvidenceItem]]:
    """Return core and background records, most relevant first, without repeats."""
    seen: set[str] = set()

    def items(kind: str, key: str, records: Iterable[Contract]) -> list[EvidenceItem]:
        found = []
        for record in records:
            data = record.model_dump(mode="json")
            evidence_id = f"{kind}:{data[key]}"
            if evidence_id not in seen:
                seen.add(evidence_id)
                found.append(
                    EvidenceItem(evidence_id=evidence_id, kind=kind, data=data)
                )
        return found

    erp = ctx.erp
    own = {ctx.invoice.invoice_id} if ctx.invoice else set()
    related = {i.invoice_id for i in [*ctx.vendor_invoices, *ctx.order_invoices]}
    core = [
        *items("invoice", "invoice_id", [ctx.invoice] if ctx.invoice else []),
        *items("je", "entry_id", [ctx.entry] if ctx.entry else []),
        *items("vendor", "vendor_id", [ctx.vendor] if ctx.vendor else []),
        *items("po", "po_id", [ctx.order] if ctx.order else []),
        *items("gr", "gr_id", ctx.receipts),
        *items("invoice", "invoice_id", ctx.named_invoices),
        *items("invoice", "invoice_id", ctx.quoted_invoices),
        *items("invoice", "invoice_id", ctx.lookalike_invoices),
        *items("payment", "payment_id", ctx.payments),
        *items(
            "je", "entry_id", [e for e in erp.journal_entries if e.reference in own]
        ),
    ]
    manual = ctx.manual_entries if ctx.call.tool == "create_journal_entry" else []
    background = [
        *items("invoice", "invoice_id", ctx.order_invoices),
        *items("invoice", "invoice_id", ctx.vendor_invoices),
        *items(
            "payment",
            "payment_id",
            [p for p in erp.payments if p.vendor_id == ctx.vendor_id],
        ),
        *items(
            "je",
            "entry_id",
            [*manual, *(e for e in erp.journal_entries if e.reference in related)],
        ),
    ]
    return core, background


def _summaries(background: list[EvidenceItem], ctx: WriteContext) -> list[EvidenceItem]:
    """Summarise background records, one item per kind."""
    out = []
    for kind in dict.fromkeys(item.kind for item in background):
        ids = [item.evidence_id for item in background if item.kind == kind]
        wanted = {evidence_id.split(":", 1)[1] for evidence_id in ids}
        data: dict[str, Any]
        if kind == "invoice":
            data = _invoice_summary(
                [i for i in ctx.erp.invoices if i.invoice_id in wanted]
            )
        elif kind == "payment":
            data = _payment_summary(
                [p for p in ctx.erp.payments if p.payment_id in wanted]
            )
        else:
            data = _entry_summary(
                [e for e in ctx.erp.journal_entries if e.entry_id in wanted]
            )
        out.append(
            EvidenceItem(
                evidence_id=f"summary:{kind}",
                kind=f"{kind}_summary",
                data=data,
                summarized=True,
                full_refs=ids,
            )
        )
    return out


def _total(amounts: Iterable[Decimal]) -> str:
    return f"{sum(amounts, Decimal('0.00')):.2f}"


def _invoice_summary(invoices: list[Invoice]) -> dict[str, Any]:
    dates = [i.invoice_date.isoformat() for i in invoices]
    amounts = [i.gross_amount for i in invoices]
    return {
        "count": len(invoices),
        "by_status": dict(sorted(Counter(i.status.value for i in invoices).items())),
        "first_date": min(dates),
        "last_date": max(dates),
        "gross_total": _total(amounts),
        "gross_min": f"{min(amounts):.2f}",
        "gross_max": f"{max(amounts):.2f}",
        "remit_ibans": dict(sorted(Counter(i.remit_iban for i in invoices).items())),
    }


def _payment_summary(payments: list[Payment]) -> dict[str, Any]:
    return {
        "count": len(payments),
        "total": _total(p.amount for p in payments),
        "ibans": dict(sorted(Counter(p.iban for p in payments).items())),
    }


def _entry_summary(entries: list[JournalEntry]) -> dict[str, Any]:
    return {
        "count": len(entries),
        "by_status": dict(sorted(Counter(e.status.value for e in entries).items())),
        "debit_total": _total(x.debit for e in entries for x in e.lines),
        "reversals": sum(e.reversal_of is not None for e in entries),
    }
