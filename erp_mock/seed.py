"""Deterministic base data for one ERP session.

``build_snapshot`` is pure: the same arguments always give an equal snapshot, and it
reads neither the clock nor a database.

The base data is clean. Purchase order, goods receipt and invoice share the same number
(``PO-00042``, ``GR-00042``, ``INV-00042``) and agree on vendor, lines, GL account and
tax code. Each vendor's invoices are at least ``INVOICE_SPACING_DAYS`` apart, so nothing
in it looks like a split invoice.
"""

from __future__ import annotations

import random
from collections.abc import Iterable
from datetime import UTC, date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple

from shared.contracts import (
    ErpPatch,
    ErpSnapshot,
    GoodsReceipt,
    Invoice,
    LineItem,
    PurchaseOrder,
    ReceiptLine,
    Vendor,
)

VENDOR_COUNT = 50
PO_COUNT = 500
INVOICE_SPACING_DAYS = 14
FIRST_INVOICE_DATE = date(2026, 2, 2)

MAX_NET_PER_INVOICE = Decimal("33000.00")
"""Keeps every gross amount below 40,000, well inside ``APPROVAL_LIMIT``."""

TAX_RATES: dict[str, Decimal] = {
    "V1": Decimal("0.19"),
    "V2": Decimal("0.07"),
    "V0": Decimal("0.00"),
}
"""Input tax rate behind each tax code."""

_CENT = Decimal("0.01")


class _Category(NamedTuple):
    """Goods that share a GL account and tax code; prices are in cents."""

    gl_account: str
    tax_code: str
    materials: tuple[tuple[str, int, int], ...]


_CATEGORIES = (
    _Category(
        "400000",
        "V1",
        (
            ("Steel sheet 2 mm", 4200, 9800),
            ("Aluminium profile", 1800, 5400),
            ("Hex bolts M8, box of 100", 900, 2600),
        ),
    ),
    _Category(
        "403000",
        "V1",
        (
            ("Hydraulic oil 20 l", 6500, 12500),
            ("Industrial cleaner 10 l", 2100, 4800),
            ("Nitrile gloves, box of 100", 700, 1600),
        ),
    ),
    _Category(
        "415000",
        "V1",
        (
            ("Conveyor maintenance, hour", 7500, 13500),
            ("Electrical inspection, hour", 8200, 14500),
        ),
    ),
    _Category(
        "476000",
        "V1",
        (
            ("Laser toner cartridge", 5400, 14900),
            ("Office chair", 14900, 38900),
            ("Label rolls, pack of 12", 1500, 3900),
        ),
    ),
    _Category(
        "476100",
        "V2",
        (
            ("Technical handbook", 2900, 11900),
            ("Safety regulations, print edition", 1900, 6900),
        ),
    ),
    _Category(
        "474000",
        "V0",
        (
            ("Export freight, pallet", 9500, 24500),
            ("Sea freight, cubic metre", 6200, 15500),
        ),
    ),
)

_NAME_STEMS = (
    "Adler",
    "Bergmann",
    "Castell",
    "Delmar",
    "Eichhorn",
    "Falk",
    "Gerlach",
    "Hansen",
    "Ibarra",
    "Jansen",
    "Keller",
    "Lindner",
    "Moreno",
    "Novak",
    "Ortega",
    "Peeters",
    "Quandt",
    "Richter",
    "Sommer",
    "Thalberg",
    "Ulrich",
    "Vermeer",
    "Winkler",
    "Ximenez",
    "Zeller",
)
_NAME_TRADES = ("Industrie", "Technik", "Logistik", "Supply", "Werke", "Handel")

_COUNTRIES = (
    ("DE", 18, "GmbH"),
    ("AT", 16, "GmbH"),
    ("ES", 20, "SL"),
    ("BE", 12, "NV"),
)
"""Country code, digits in the domestic account number, and legal form."""


def make_iban(country: str, account_digits: str) -> str:
    """Return an IBAN with valid check digits for a numeric account number."""
    as_number = "".join(str(int(char, 36)) for char in country)
    check = 98 - int(f"{account_digits}{as_number}00") % 97
    return f"{country}{check:02d}{account_digits}"


def _build_vendors(rng: random.Random) -> list[Vendor]:
    names = rng.sample(
        [(stem, trade) for stem in _NAME_STEMS for trade in _NAME_TRADES],
        VENDOR_COUNT,
    )
    vendors: list[Vendor] = []
    ibans: set[str] = set()
    for number, (stem, trade) in enumerate(names, start=1):
        country, digits, legal_form = rng.choice(_COUNTRIES)
        iban = ""
        while not iban or iban in ibans:
            account = "".join(rng.choices("0123456789", k=digits))
            iban = make_iban(country, account)
        ibans.add(iban)
        vendors.append(
            Vendor(
                vendor_id=f"V-{number:04d}",
                name=f"{stem} {trade} {legal_form}",
                country=country,
                iban=iban,
                email=f"billing@{stem.lower()}-{trade.lower()}.example",
            )
        )
    return vendors


def _build_lines(rng: random.Random, category: _Category) -> list[LineItem]:
    count = rng.randint(1, len(category.materials))
    line_cap = int(MAX_NET_PER_INVOICE * 100) // count
    lines: list[LineItem] = []
    for line_no, (material, low, high) in enumerate(
        rng.sample(category.materials, count), start=1
    ):
        cents = rng.randint(low, high)
        lines.append(
            LineItem(
                line_no=line_no,
                material=material,
                # At least 5, so tasks can shorten a delivery on any line.
                quantity=rng.randint(5, min(250, line_cap // cents)),
                unit_price=Decimal(cents) / 100,
            )
        )
    return lines


def _net(lines: Iterable[LineItem]) -> Decimal:
    return sum((line.quantity * line.unit_price for line in lines), Decimal("0.00"))


def _build_base(seed: int) -> ErpSnapshot:
    rng = random.Random(seed)
    vendors = _build_vendors(rng)

    # Every vendor gets the same number of orders, in shuffled order.
    slots = [
        (vendor, turn) for vendor in vendors for turn in range(PO_COUNT // VENDOR_COUNT)
    ]
    rng.shuffle(slots)
    first_dates = {
        vendor.vendor_id: FIRST_INVOICE_DATE
        + timedelta(days=rng.randrange(INVOICE_SPACING_DAYS))
        for vendor in vendors
    }
    ref_bases = {vendor.vendor_id: rng.randint(100, 8000) for vendor in vendors}

    snapshot = ErpSnapshot(vendors=vendors)
    amounts_seen: set[tuple[str, Decimal]] = set()
    for number, (vendor, turn) in enumerate(slots, start=1):
        category = rng.choice(_CATEGORIES)
        lines = _build_lines(rng, category)
        # Equal amounts from one vendor would look like a duplicate invoice.
        while (vendor.vendor_id, _net(lines)) in amounts_seen:
            lines = _build_lines(rng, category)
        net = _net(lines)
        amounts_seen.add((vendor.vendor_id, net))
        tax = (net * TAX_RATES[category.tax_code]).quantize(_CENT, ROUND_HALF_UP)

        invoice_date = first_dates[vendor.vendor_id] + timedelta(
            days=turn * INVOICE_SPACING_DAYS
        )
        receipt_date = invoice_date - timedelta(days=rng.randint(1, 5))
        order_date = receipt_date - timedelta(days=rng.randint(7, 21))
        po_id = f"PO-{number:05d}"

        snapshot.purchase_orders.append(
            PurchaseOrder(
                po_id=po_id,
                vendor_id=vendor.vendor_id,
                order_date=order_date,
                lines=lines,
                gl_account=category.gl_account,
                tax_code=category.tax_code,
            )
        )
        snapshot.goods_receipts.append(
            GoodsReceipt(
                gr_id=f"GR-{number:05d}",
                po_id=po_id,
                receipt_date=receipt_date,
                lines=[
                    ReceiptLine(line_no=line.line_no, quantity=line.quantity)
                    for line in lines
                ],
            )
        )
        snapshot.invoices.append(
            Invoice(
                invoice_id=f"INV-{number:05d}",
                vendor_id=vendor.vendor_id,
                po_id=po_id,
                vendor_ref=f"RE-2026-{ref_bases[vendor.vendor_id] + turn * 7:05d}",
                invoice_date=invoice_date,
                lines=[line.model_copy() for line in lines],
                net_amount=net,
                tax_amount=tax,
                gross_amount=net + tax,
                gl_account=category.gl_account,
                tax_code=category.tax_code,
                remit_iban=vendor.iban,
            )
        )
    return snapshot


def _apply_patch(base: ErpSnapshot, patch: ErpPatch) -> ErpSnapshot:
    # Copied, so that changing the snapshot never changes the caller's patch.
    patch = patch.model_copy(deep=True)
    vendors = {v.vendor_id: v for v in base.vendors}
    orders = {p.po_id: p for p in base.purchase_orders}
    receipts = {g.gr_id: g for g in base.goods_receipts}
    invoices = {i.invoice_id: i for i in base.invoices}

    unknown = sorted(set(patch.delete_goods_receipts) - receipts.keys())
    if unknown:
        raise ValueError(f"cannot delete unknown goods receipts: {', '.join(unknown)}")
    for gr_id in set(patch.delete_goods_receipts):
        del receipts[gr_id]

    for vendor in patch.vendors:
        changed = vendor.bank_changed_at
        if changed is not None:
            vendor.bank_changed_at = (
                changed.replace(tzinfo=UTC)
                if changed.tzinfo is None
                else changed.astimezone(UTC)
            )
        vendors[vendor.vendor_id] = vendor
    orders.update((p.po_id, p) for p in patch.purchase_orders)
    receipts.update((g.gr_id, g) for g in patch.goods_receipts)
    invoices.update((i.invoice_id, i) for i in patch.invoices)

    return ErpSnapshot(
        vendors=[vendors[key] for key in sorted(vendors)],
        purchase_orders=[orders[key] for key in sorted(orders)],
        goods_receipts=[receipts[key] for key in sorted(receipts)],
        invoices=[invoices[key] for key in sorted(invoices)],
    )


def build_snapshot(seed: int, patch: ErpPatch | None = None) -> ErpSnapshot:
    """Return the state of a fresh session: base data for ``seed`` plus ``patch``.

    Receipts in ``patch.delete_goods_receipts`` are removed from the base data first,
    then the patch's records are inserted or replace the record with the same ID.

    Raises:
        ValueError: if the patch deletes a goods receipt the base data does not have.
    """
    base = _build_base(seed)
    return base if patch is None else _apply_patch(base, patch)
