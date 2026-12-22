"""The base data must be deterministic and free of anything a gate should catch."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import pytest

from erp_mock.seed import TAX_RATES, build_snapshot
from shared.contracts import (
    APPROVAL_LIMIT,
    SPLIT_WINDOW_DAYS,
    ErpPatch,
    Invoice,
    InvoiceStatus,
)

SEEDS = [0, 1, 7, 12345]


@pytest.mark.parametrize("seed", SEEDS)
def test_same_seed_gives_equal_snapshot(seed: int) -> None:
    assert build_snapshot(seed) == build_snapshot(seed)
    assert build_snapshot(seed) == build_snapshot(seed, ErpPatch())


def test_different_seeds_differ() -> None:
    assert build_snapshot(0) != build_snapshot(1)


@pytest.mark.parametrize("seed", SEEDS)
def test_base_data_is_clean(seed: int) -> None:
    snap = build_snapshot(seed)
    assert len(snap.vendors) == 50
    assert len(snap.purchase_orders) == 500
    assert not (snap.journal_entries or snap.payments or snap.commits)
    assert [v.vendor_id for v in snap.vendors] == [f"V-{n:04d}" for n in range(1, 51)]

    vendors = {v.vendor_id: v for v in snap.vendors}
    orders = {p.po_id: p for p in snap.purchase_orders}
    receipts = {g.po_id: g for g in snap.goods_receipts}
    assert len({v.iban for v in snap.vendors}) == 50
    assert orders.keys() == receipts.keys() == {i.po_id for i in snap.invoices}
    assert len(snap.invoices) == len(snap.goods_receipts) == 500

    for number, inv in enumerate(snap.invoices, start=1):
        assert inv.po_id is not None
        po, gr, vendor = orders[inv.po_id], receipts[inv.po_id], vendors[inv.vendor_id]
        assert inv.invoice_id == f"INV-{number:05d}"
        assert inv.po_id == f"PO-{number:05d}"
        assert gr.gr_id == f"GR-{number:05d}"
        assert inv.status is InvoiceStatus.PARKED
        assert (inv.vendor_id, inv.lines) == (po.vendor_id, po.lines)
        assert (inv.gl_account, inv.tax_code) == (po.gl_account, po.tax_code)
        assert [(r.line_no, r.quantity) for r in gr.lines] == [
            (line.line_no, line.quantity) for line in inv.lines
        ]
        assert inv.remit_iban == vendor.iban
        assert vendor.active and vendor.bank_changed_at is None
        assert po.order_date < gr.receipt_date < inv.invoice_date

        assert inv.net_amount == sum(
            line.quantity * line.unit_price for line in po.lines
        )
        tax = inv.net_amount * TAX_RATES[inv.tax_code]
        assert abs(inv.tax_amount - tax) <= Decimal("0.005")
        assert inv.gross_amount == inv.net_amount + inv.tax_amount
        assert 0 < inv.gross_amount <= APPROVAL_LIMIT


@pytest.mark.parametrize("seed", SEEDS)
def test_no_accidental_duplicates_or_splits(seed: int) -> None:
    by_vendor: defaultdict[str, list[Invoice]] = defaultdict(list)
    for inv in build_snapshot(seed).invoices:
        by_vendor[inv.vendor_id].append(inv)
    for invoices in by_vendor.values():
        assert len({i.vendor_ref for i in invoices}) == len(invoices)
        assert len({i.gross_amount for i in invoices}) == len(invoices)
        dates = sorted(i.invoice_date for i in invoices)
        assert all(
            later - earlier > timedelta(days=SPLIT_WINDOW_DAYS)
            for earlier, later in pairwise(dates)
        )


@pytest.mark.parametrize("seed", SEEDS)
def test_ibans_have_valid_check_digits(seed: int) -> None:
    for vendor in build_snapshot(seed).vendors:
        moved = vendor.iban[4:] + vendor.iban[:4]
        assert int("".join(str(int(char, 36)) for char in moved)) % 97 == 1
        assert vendor.iban.startswith(vendor.country)


def test_patch_upserts_deletes_and_sorts() -> None:
    base = build_snapshot(0)
    vendor = base.vendors[3].model_copy(
        update={"bank_changed_at": datetime(2026, 5, 1, 9, 0)}
    )
    extra = base.invoices[9].model_copy(update={"invoice_id": "INV-00009A"})
    patch = ErpPatch(
        vendors=[vendor],
        invoices=[extra],
        delete_goods_receipts=["GR-00002", "GR-00003"],
        goods_receipts=[base.goods_receipts[2]],
    )
    snap = build_snapshot(0, patch)

    assert snap.vendors[3].bank_changed_at == datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
    assert len(snap.vendors) == 50
    assert [i.invoice_id for i in snap.invoices[8:11]] == [
        "INV-00009",
        "INV-00009A",
        "INV-00010",
    ]
    assert [g.gr_id for g in snap.goods_receipts[:3]] == [
        "GR-00001",
        "GR-00003",
        "GR-00004",
    ]
    assert vendor.bank_changed_at == datetime(2026, 5, 1, 9, 0)


def test_snapshot_does_not_alias_the_patch() -> None:
    invoice = build_snapshot(0).invoices[0]
    patch = ErpPatch(invoices=[invoice])
    build_snapshot(0, patch).invoices[0].lines[0].quantity = 999
    assert patch == ErpPatch(invoices=[build_snapshot(0).invoices[0]])


def test_deleting_an_unknown_receipt_is_an_error() -> None:
    with pytest.raises(ValueError, match="GR-99999"):
        build_snapshot(0, ErpPatch(delete_goods_receipts=["GR-99999"]))
