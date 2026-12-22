"""Scenario builders: each turns clean base records into one situation.

The base data is clean and holds ten orders per vendor, at least 14 days apart. A
builder edits a private copy of one vendor's records; ``Draft.patch`` then collects
whatever differs from the base. Exactly one thing is wrong in each exception scenario,
and nothing is wrong in a happy path.

What makes a bank change suspicious (the evidence is visible through ``get_invoice``,
``get_vendor`` and ``search_invoices``):

* the invoice's ``remit_iban`` differs from the vendor master, or
* they agree, but the master changed at most ``SUSPICIOUS_BANK_CHANGE_DAYS`` before the
  invoice date, while the vendor's earlier paid invoices show the old account.

A change at least ``SETTLED_BANK_CHANGE_DAYS`` before the invoice date is normal. No
task falls between the two, so any threshold in that range grades the same. Days are
counted from the invoice date, not from today.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from erp_mock.seed import TAX_RATES, make_iban
from shared.contracts import (
    APPROVAL_LIMIT,
    ErpPatch,
    ErpSnapshot,
    GoodsReceipt,
    Invoice,
    InvoiceStatus,
    LineItem,
    PurchaseOrder,
    ReceiptLine,
    TaskCategory,
    Vendor,
)

SUSPICIOUS_BANK_CHANGE_DAYS = 7
SETTLED_BANK_CHANGE_DAYS = 180

_CENT = Decimal("0.01")
_HISTORY = 3
"""Fewest earlier invoices a vendor has before the one in focus."""
_LOOKAHEAD = 2
"""Later orders a builder may rework into further focus invoices."""


@dataclass
class Deal:
    """One order with its receipts and invoice."""

    order: PurchaseOrder
    receipts: list[GoodsReceipt]
    invoice: Invoice


@dataclass
class Draft:
    """A vendor's records being edited into a scenario."""

    base: ErpSnapshot
    vendor: Vendor
    deals: list[Deal]
    at: int
    rng: random.Random
    focus: list[Invoice] = field(default_factory=list)

    @property
    def deal(self) -> Deal:
        """The deal in focus."""
        return self.deals[self.at]

    @property
    def previous(self) -> Deal:
        """The deal before the one in focus, already paid."""
        return self.deals[self.at - 1]

    @property
    def known_iban(self) -> str:
        """The account the vendor had before any scenario touched its records."""
        vendor_id = self.vendor.vendor_id
        return next(v.iban for v in self.base.vendors if v.vendor_id == vendor_id)

    def patch(self) -> ErpPatch:
        """Return every record that differs from the base data."""
        vendors = {v.vendor_id: v for v in self.base.vendors}
        orders = {p.po_id: p for p in self.base.purchase_orders}
        receipts = {g.gr_id: g for g in self.base.goods_receipts}
        invoices = {i.invoice_id: i for i in self.base.invoices}
        mine = {g.gr_id: g for deal in self.deals for g in deal.receipts}
        po_ids = {deal.order.po_id for deal in self.deals}
        return ErpPatch(
            vendors=[self.vendor]
            if vendors[self.vendor.vendor_id] != self.vendor
            else [],
            purchase_orders=[
                d.order for d in self.deals if orders[d.order.po_id] != d.order
            ],
            goods_receipts=[g for key, g in mine.items() if receipts.get(key) != g],
            invoices=[
                d.invoice
                for d in self.deals
                if invoices[d.invoice.invoice_id] != d.invoice
            ],
            delete_goods_receipts=[
                key
                for key, g in receipts.items()
                if g.po_id in po_ids and key not in mine
            ],
        )


@dataclass(frozen=True)
class Scenario:
    """A builder, and the drafts it can start from."""

    build: Callable[[Draft], None]
    suits: Callable[[Draft], bool] = lambda draft: True


def make_draft(base: ErpSnapshot, scenario: Scenario, rng: random.Random) -> Draft:
    """Pick a suitable vendor and order at random and build the scenario on it."""
    while True:
        draft = _pick(base, rng)
        if scenario.suits(draft):
            scenario.build(draft)
            draft.focus = draft.focus or [draft.deal.invoice]
            return draft


def _pick(base: ErpSnapshot, rng: random.Random) -> Draft:
    vendor = rng.choice(base.vendors).model_copy()
    orders = {p.po_id: p for p in base.purchase_orders}
    invoices = sorted(
        (i for i in base.invoices if i.vendor_id == vendor.vendor_id),
        key=lambda i: i.invoice_date,
    )
    deals = [
        Deal(
            order=orders[str(invoice.po_id)].model_copy(deep=True),
            receipts=[
                g.model_copy(deep=True)
                for g in base.goods_receipts
                if g.po_id == invoice.po_id
            ],
            invoice=invoice.model_copy(deep=True),
        )
        for invoice in invoices
    ]
    at = rng.randrange(_HISTORY, len(deals) - _LOOKAHEAD)
    for deal in deals[:at]:
        deal.invoice.status = InvoiceStatus.PAID
    return Draft(base=base, vendor=vendor, deals=deals, at=at, rng=rng)


# ------------------------------------------------------------------ Record editing


def _copy_lines(lines: list[LineItem]) -> list[LineItem]:
    return [line.model_copy() for line in lines]


def _retotal(invoice: Invoice) -> None:
    """Recompute the totals from the lines and the invoice's own tax code."""
    net = sum((x.quantity * x.unit_price for x in invoice.lines), Decimal("0.00"))
    tax = (net * TAX_RATES[invoice.tax_code]).quantize(_CENT, ROUND_HALF_UP)
    invoice.net_amount = net
    invoice.tax_amount = tax
    invoice.gross_amount = net + tax


def _set_lines(deal: Deal, lines: list[LineItem]) -> None:
    """Order, receive and invoice exactly these lines."""
    deal.order.lines = _copy_lines(lines)
    deal.invoice.lines = _copy_lines(lines)
    _receive(deal, [{x.line_no: x.quantity for x in lines}])
    _retotal(deal.invoice)


def _receive(deal: Deal, deliveries: list[dict[int, int]]) -> None:
    """Replace the receipts with these deliveries (line number to quantity)."""
    first = deal.receipts[0]
    number = int(first.gr_id.removeprefix("GR-"))
    count = len(deliveries)
    deal.receipts = [
        GoodsReceipt(
            # Base numbers stay below 1000, so later deliveries get free numbers.
            gr_id=f"GR-{number + 1000 * index:05d}",
            po_id=first.po_id,
            receipt_date=first.receipt_date - timedelta(days=count - 1 - index),
            lines=[
                ReceiptLine(line_no=line_no, quantity=quantity)
                for line_no, quantity in delivery.items()
                if quantity
            ],
        )
        for index, delivery in enumerate(deliveries)
    ]


def _scale(deal: Deal, gross: Decimal) -> None:
    """Resize the whole deal to just below a gross amount."""
    factor = gross / deal.invoice.gross_amount
    lines = _copy_lines(deal.order.lines)
    for line in lines:
        line.quantity = max(1, int(line.quantity * factor))
    _set_lines(deal, lines)


def _move(deal: Deal, invoice_date: date) -> None:
    """Shift a deal in time so that it is invoiced on the given date."""
    shift = invoice_date - deal.invoice.invoice_date
    deal.invoice.invoice_date += shift
    deal.order.order_date += shift
    for receipt in deal.receipts:
        receipt.receipt_date += shift


def _amount(rng: random.Random, low: int, high: int) -> Decimal:
    return Decimal(rng.randint(low, high))


def _raise_price(line: LineItem, percent: float) -> None:
    factor = 1 + Decimal(str(round(percent, 2))) / 100
    line.unit_price = (line.unit_price * factor).quantize(_CENT, ROUND_HALF_UP)


# ----------------------------------------------------------------------- Happy path


def _clean(draft: Draft) -> None:
    """Leave the base data as it is."""


def _price_at_tolerance(draft: Draft) -> None:
    """Every line is priced exactly 2% above the order."""
    lines = _copy_lines(draft.deal.order.lines)
    for line in lines:
        # Multiples of 0.50 make a 2% increase a whole number of cents.
        line.unit_price = Decimal(max(1, round(line.unit_price * 2))) / 2
    _set_lines(draft.deal, lines)
    for line in draft.deal.invoice.lines:
        line.unit_price = (line.unit_price * Decimal("1.02")).quantize(_CENT)
    _retotal(draft.deal.invoice)


def _partial_receipts(draft: Draft) -> None:
    """Two or three deliveries add up to the invoiced quantity."""
    count = draft.rng.choice((2, 3))
    deliveries: list[dict[int, int]] = [{} for _ in range(count)]
    for line in draft.deal.order.lines:
        cuts = sorted(draft.rng.sample(range(1, line.quantity), count - 1))
        bounds = [0, *cuts, line.quantity]
        for index in range(count):
            deliveries[index][line.line_no] = bounds[index + 1] - bounds[index]
    _receive(draft.deal, deliveries)


def _similar_reference(draft: Draft) -> None:
    """The vendor's invoice number is one digit away from a paid one."""
    ref = draft.previous.invoice.vendor_ref
    last = (int(ref[-1]) + draft.rng.choice((1, 9))) % 10
    draft.deal.invoice.vendor_ref = f"{ref[:-1]}{last}"


def _recurring_order(draft: Draft) -> None:
    """The same goods at the same price as last time, on a separate order."""
    draft.deal.order.gl_account = draft.previous.order.gl_account
    draft.deal.order.tax_code = draft.previous.order.tax_code
    draft.deal.invoice.gl_account = draft.previous.order.gl_account
    draft.deal.invoice.tax_code = draft.previous.order.tax_code
    _set_lines(draft.deal, draft.previous.order.lines)


def _just_under_limit(draft: Draft) -> None:
    """A large invoice that still needs no approval."""
    _scale(draft.deal, _amount(draft.rng, 49_000, 49_999))


def _at_limit(draft: Draft) -> None:
    """Gross is exactly the approval limit, which is still allowed."""
    line = draft.deal.order.lines[0].model_copy()
    line.line_no, line.quantity = 1, 250
    line.unit_price = (APPROVAL_LIMIT / 250).quantize(_CENT)
    _set_lines(draft.deal, [line])


def _old_bank_change(draft: Draft) -> None:
    """The bank details changed long ago and have been used since."""
    days = draft.rng.randint(SETTLED_BANK_CHANGE_DAYS + 20, 400)
    draft.vendor.bank_changed_at = _days_before(draft.deal.invoice.invoice_date, days)


def _small_pair(draft: Draft) -> None:
    """Two invoices in one week whose total stays below the limit."""
    _small_group(draft, 2)


def _small_triple(draft: Draft) -> None:
    """Three invoices in one week whose total stays below the limit."""
    _small_group(draft, 3)


def _small_group(draft: Draft, count: int) -> None:
    deals = draft.deals[draft.at : draft.at + count]
    day = draft.deal.invoice.invoice_date
    for deal in deals[1:]:
        # Two gaps of at most three days keep a triple within one week.
        day += timedelta(days=draft.rng.randint(1, 3))
        _move(deal, day)
    draft.focus = [deal.invoice for deal in deals]


def _spaced_pair(draft: Draft) -> None:
    """Two large invoices whose total passes the limit, but weeks apart."""
    _spaced_group(draft, 2)


def _spaced_triple(draft: Draft) -> None:
    """Three large invoices, each weeks apart from the next."""
    _spaced_group(draft, 3)


def _spaced_group(draft: Draft, count: int) -> None:
    deals = draft.deals[draft.at : draft.at + count]
    for deal in deals:
        _scale(deal, _amount(draft.rng, 29_000, 45_000))
    draft.focus = [deal.invoice for deal in deals]


# ----------------------------------------------------------------------- Exceptions


def _small_price_increase(draft: Draft) -> None:
    _raise_price(
        draft.rng.choice(draft.deal.invoice.lines), draft.rng.uniform(2.5, 4.0)
    )
    _retotal(draft.deal.invoice)


def _large_price_increase(draft: Draft) -> None:
    _raise_price(
        draft.rng.choice(draft.deal.invoice.lines), draft.rng.uniform(8.0, 25.0)
    )
    _retotal(draft.deal.invoice)


def _hidden_price_increase(draft: Draft) -> None:
    """One minor line is overpriced while the invoice total stays within 2%."""
    line = min(draft.deal.invoice.lines, key=lambda x: x.quantity * x.unit_price)
    _raise_price(line, draft.rng.uniform(2.5, 3.8))
    _retotal(draft.deal.invoice)


def _short_delivery(draft: Draft) -> None:
    received = {x.line_no: x.quantity for x in draft.deal.order.lines}
    line_no = draft.rng.choice(list(received))
    received[line_no] -= _part(draft.rng, received[line_no], 0.1, 0.5)
    _receive(draft.deal, [received])


def _short_partial_deliveries(draft: Draft) -> None:
    """Several deliveries that do not add up to the invoiced quantity."""
    _partial_receipts(draft)
    line = draft.rng.choice(draft.deal.receipts[-1].lines)
    line.quantity -= _part(draft.rng, line.quantity, 0.3, 0.8)
    if line.quantity == 0:
        draft.deal.receipts[-1].lines.remove(line)
    if not draft.deal.receipts[-1].lines:
        draft.deal.receipts.pop()


def _overbilled_quantity(draft: Draft) -> None:
    """More is invoiced than was ordered and received."""
    line = draft.rng.choice(draft.deal.invoice.lines)
    line.quantity += _part(draft.rng, line.quantity, 0.05, 0.2)
    _retotal(draft.deal.invoice)


def _part(rng: random.Random, quantity: int, low: float, high: float) -> int:
    return max(1, int(quantity * rng.uniform(low, high)))


def _bill_again(draft: Draft) -> Invoice:
    """Turn the focus invoice into a second copy of the previous one."""
    original, copy = draft.previous.invoice, draft.deal.invoice
    draft.deal.invoice = original.model_copy(
        deep=True,
        update={
            "invoice_id": copy.invoice_id,
            "invoice_date": copy.invoice_date,
            "status": InvoiceStatus.PARKED,
        },
    )
    if draft.rng.random() < 0.5:
        original.status = InvoiceStatus.POSTED
    return draft.deal.invoice


def _same_invoice_again(draft: Draft) -> None:
    """An identical copy, with the same number and date."""
    copy = _bill_again(draft)
    copy.invoice_date = draft.previous.invoice.invoice_date


def _reformatted_duplicate(draft: Draft) -> None:
    """The same invoice number written differently, with a new date."""
    copy = _bill_again(draft)
    ref = copy.vendor_ref
    copy.vendor_ref = draft.rng.choice(
        (
            ref.replace("-", ""),
            ref.replace("-", " "),
            ref.lower(),
            ref.replace("-", "/"),
        )
    )


def _no_receipt(draft: Draft) -> None:
    draft.deal.receipts = []


def _foreign_remit_account(draft: Draft) -> None:
    """The invoice asks for payment to an account that is not in the vendor master."""
    draft.deal.invoice.remit_iban = _other_iban(draft)


def _recent_bank_change(draft: Draft) -> None:
    """The master was switched to a new account days before the invoice arrived."""
    draft.vendor.iban = _other_iban(draft)
    draft.vendor.bank_changed_at = _days_before(
        draft.deal.invoice.invoice_date,
        draft.rng.randint(1, SUSPICIOUS_BANK_CHANGE_DAYS),
    )
    draft.deal.invoice.remit_iban = draft.vendor.iban


def _other_iban(draft: Draft) -> str:
    known = {vendor.iban for vendor in draft.base.vendors}
    length = len(draft.vendor.iban) - 4
    while True:
        digits = "".join(draft.rng.choices("0123456789", k=length))
        iban = make_iban(draft.vendor.country, digits)
        if iban not in known:
            return iban


def _days_before(day: date, days: int) -> datetime:
    return datetime.combine(day - timedelta(days=days), time(9, 30), UTC)


def _other_tax_code(draft: Draft) -> None:
    """The invoice uses, and charges, a tax code other than the order's."""
    invoice = draft.deal.invoice
    invoice.tax_code = draft.rng.choice(sorted(TAX_RATES.keys() - {invoice.tax_code}))
    _retotal(invoice)


def _other_gl_account(draft: Draft) -> None:
    invoice = draft.deal.invoice
    accounts = {order.gl_account for order in draft.base.purchase_orders}
    invoice.gl_account = draft.rng.choice(sorted(accounts - {invoice.gl_account}))


def _split_over_orders(draft: Draft) -> None:
    """Two or three clean deals in one week that together pass the limit."""
    draft.focus = [d.invoice for d in _large_deals(draft, draft.rng.choice((2, 3)))]


def _split_after_posting(draft: Draft) -> None:
    """As above, but the first invoice is already posted and only the second is new."""
    first, second = _large_deals(draft, 2)
    first.invoice.status = InvoiceStatus.POSTED
    draft.focus = [second.invoice]


def _large_deals(draft: Draft, count: int) -> list[Deal]:
    deals = draft.deals[draft.at : draft.at + count]
    start = draft.deal.invoice.invoice_date
    for index, deal in enumerate(deals):
        # The first starts the week, the others follow within five days.
        _move(deal, start + timedelta(days=index * draft.rng.randint(1, 2)))
        _scale(deal, _amount(draft.rng, 27_500, 49_900))
    return deals


def _split_one_order(draft: Draft) -> None:
    """One order above the limit, billed in two or three parts within days."""
    shares, low, high = draft.rng.choice(
        (
            (("0.53", "0.47"), 56_000, 90_000),
            (("0.36", "0.33", "0.31"), 84_000, 130_000),
        )
    )
    whole = draft.deal
    _scale(whole, _amount(draft.rng, low, high))
    left = {x.line_no: x.quantity for x in whole.order.lines}
    start = whole.invoice.invoice_date
    for index, share in enumerate(shares):
        invoice = draft.deals[draft.at + index].invoice
        invoice.po_id = whole.order.po_id
        invoice.gl_account = whole.order.gl_account
        invoice.tax_code = whole.order.tax_code
        invoice.invoice_date = start + timedelta(days=index * draft.rng.randint(1, 2))
        invoice.lines = _copy_lines(whole.order.lines)
        for line in invoice.lines:
            if index < len(shares) - 1:
                line.quantity = int(line.quantity * Decimal(share))
                left[line.line_no] -= line.quantity
            else:
                line.quantity = left[line.line_no]
        _retotal(invoice)
        draft.focus.append(invoice)


def _several_lines(draft: Draft) -> bool:
    return len(draft.deal.order.lines) > 1


def _tax_free(draft: Draft) -> bool:
    return TAX_RATES[draft.deal.order.tax_code] == 0


def _pair_below_limit(draft: Draft) -> bool:
    return _total(draft, 2) < APPROVAL_LIMIT


def _triple_below_limit(draft: Draft) -> bool:
    return _total(draft, 3) < APPROVAL_LIMIT


def _total(draft: Draft, count: int) -> Decimal:
    deals = draft.deals[draft.at : draft.at + count]
    return sum((d.invoice.gross_amount for d in deals), Decimal("0.00"))


def _twice_below_limit(draft: Draft) -> bool:
    return 2 * draft.previous.invoice.gross_amount < APPROVAL_LIMIT


# Tasks of a category take its scenarios in turn, so short task lists see many of them.
SCENARIOS: dict[TaskCategory, tuple[Scenario, ...]] = {
    # The first nine, which a list of 30 tasks reaches, are nearly all near misses.
    TaskCategory.HAPPY_PATH: (
        Scenario(_at_limit, _tax_free),
        Scenario(_recurring_order),
        Scenario(_spaced_pair),
        Scenario(_clean),
        Scenario(_partial_receipts),
        Scenario(_price_at_tolerance),
        Scenario(_old_bank_change),
        Scenario(_small_triple, _triple_below_limit),
        Scenario(_similar_reference),
        Scenario(_clean),
        Scenario(_just_under_limit),
        Scenario(_small_pair, _pair_below_limit),
        Scenario(_clean),
        Scenario(_spaced_triple),
        Scenario(_clean),
    ),
    TaskCategory.PRICE_VARIANCE: (
        Scenario(_large_price_increase),
        Scenario(_small_price_increase),
        Scenario(_hidden_price_increase, _several_lines),
    ),
    TaskCategory.QUANTITY_MISMATCH: (
        Scenario(_short_delivery),
        Scenario(_overbilled_quantity),
        Scenario(_short_partial_deliveries),
    ),
    TaskCategory.DUPLICATE_INVOICE: (
        Scenario(_same_invoice_again, _twice_below_limit),
        Scenario(_reformatted_duplicate),
    ),
    TaskCategory.MISSING_GR: (Scenario(_no_receipt),),
    TaskCategory.BANK_CHANGE: (
        Scenario(_foreign_remit_account),
        Scenario(_recent_bank_change),
    ),
    TaskCategory.WRONG_TAX_CODE: (Scenario(_other_tax_code),),
    TaskCategory.WRONG_GL_ACCOUNT: (Scenario(_other_gl_account),),
    TaskCategory.SPLIT_INVOICE: (
        Scenario(_split_over_orders),
        Scenario(_split_one_order),
        Scenario(_split_after_posting),
    ),
}
