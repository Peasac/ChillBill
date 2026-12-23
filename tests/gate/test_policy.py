"""Every rule at its boundary, plus the clean cases that must pass."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from gate.arguments import argument_problems
from gate.policy import POLICY_PATH, Policy, load_policy
from shared.contracts import (
    Decision,
    ErpSnapshot,
    Invoice,
    InvoiceStatus,
    JournalEntry,
    JournalLine,
    JournalStatus,
    Payment,
    ReceiptLine,
    ToolCall,
)
from tests.gate.conftest import (
    IBAN,
    OTHER_IBAN,
    TODAY,
    add_deal,
    call,
    context,
    findings,
    make_deal,
    pay,
    post,
)

BLOCK, ESCALATE = Decision.BLOCK, Decision.ESCALATE


def retotal(invoice: Invoice) -> None:
    net = sum((x.quantity * x.unit_price for x in invoice.lines), Decimal("0.00"))
    invoice.net_amount = net
    invoice.tax_amount = (net * Decimal("0.19")).quantize(Decimal("0.01"))
    invoice.gross_amount = net + invoice.tax_amount


def resize(erp: ErpSnapshot, index: int, gross: str) -> None:
    """Give a deal this exact gross amount, tax free and still consistent."""
    order, invoice = erp.purchase_orders[index], erp.invoices[index]
    for record in (order, invoice):
        record.tax_code = "V0"
        record.lines[0].quantity = 1
        record.lines[0].unit_price = Decimal(gross)
    invoice.net_amount = invoice.gross_amount = Decimal(gross)
    invoice.tax_amount = Decimal("0.00")


# ----------------------------------------------------------------- Clean cases


def test_clean_posting_passes(erp: ErpSnapshot) -> None:
    assert findings(erp, post()) == {}


def test_clean_payment_passes(erp: ErpSnapshot) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    assert findings(erp, pay()) == {}


@pytest.mark.parametrize("iban", ["DE89 3704 0044 0532 0130 00", IBAN.lower()])
def test_iban_spelling_does_not_matter(erp: ErpSnapshot, iban: str) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    erp.invoices[0].remit_iban = iban
    assert findings(erp, pay(iban=iban)) == {}


def test_blocking_an_invoice_with_problems_is_clean(erp: ErpSnapshot) -> None:
    erp.goods_receipts.clear()
    erp.invoices[0].lines[0].unit_price = Decimal("500.00")
    proposed = call("block_invoice", invoice_id="INV-00001", reason="price")
    assert findings(erp, proposed) == {}


# ---------------------------------------------------------------- Target, state


@pytest.mark.parametrize(
    "proposed",
    [
        post(invoice_id="INV-9"),
        pay(invoice_id=""),
        call("block_invoice", invoice_id="inv-00001", reason="x"),
        call("reverse_journal_entry", entry_id="JE-9", reason="x"),
        call("update_vendor_bank", vendor_id="V-9", iban=IBAN, reason="x"),
    ],
)
def test_missing_target_blocks(erp: ErpSnapshot, proposed: Any) -> None:
    assert findings(erp, proposed)["REF-001"].decision is BLOCK


@pytest.mark.parametrize("status", ["BLOCKED", "POSTED", "PAID"])
def test_only_parked_invoices_are_posted(erp: ErpSnapshot, status: str) -> None:
    erp.invoices[0].status = InvoiceStatus(status)
    assert findings(erp, post())["STATE-001"].decision is BLOCK


@pytest.mark.parametrize("status", ["PARKED", "BLOCKED", "PAID"])
def test_only_posted_invoices_are_paid(erp: ErpSnapshot, status: str) -> None:
    erp.invoices[0].status = InvoiceStatus(status)
    assert "STATE-002" in findings(erp, pay())


def test_existing_payment_blocks_another(erp: ErpSnapshot) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    erp.payments.append(
        Payment(
            payment_id="PAY-1",
            invoice_id="INV-00001",
            vendor_id="V-0001",
            amount=Decimal("1190.00"),
            iban=IBAN,
        )
    )
    assert "PAY-1" in findings(erp, pay())["STATE-002"].reason


def test_inactive_or_missing_vendor_blocks(erp: ErpSnapshot) -> None:
    erp.vendors[0].active = False
    assert "inactive" in findings(erp, post())["VENDOR-001"].reason
    erp.vendors.clear()
    assert "does not exist" in findings(erp, post())["VENDOR-001"].reason


@pytest.mark.parametrize(
    ("field", "value"),
    [("net_amount", "1000.01"), ("gross_amount", "1190.01"), ("tax_amount", "189.99")],
)
def test_totals_must_add_up_to_the_cent(
    erp: ErpSnapshot, field: str, value: str
) -> None:
    setattr(erp.invoices[0], field, Decimal(value))
    assert findings(erp, post())["ARITH-001"].decision is BLOCK


def test_non_positive_invoice_blocks(erp: ErpSnapshot) -> None:
    resize(erp, 0, "0.00")
    assert "not positive" in findings(erp, post())["ARITH-001"].reason


# ----------------------------------------------------------------- 3-way match


def test_invoice_without_order_escalates(erp: ErpSnapshot) -> None:
    erp.invoices[0].po_id = None
    found = findings(erp, post())
    assert found.keys() == {"PO-001"}
    assert found["PO-001"].decision is ESCALATE


def test_order_that_does_not_exist_blocks(erp: ErpSnapshot) -> None:
    erp.invoices[0].po_id = "PO-9"
    assert findings(erp, post())["PO-002"].decision is BLOCK


@pytest.mark.parametrize(
    ("field", "value"), [("vendor_id", "V-0002"), ("currency", "USD"), ("lines", [])]
)
def test_order_must_agree(erp: ErpSnapshot, field: str, value: Any) -> None:
    setattr(erp.purchase_orders[0], field, value)
    assert "PO-002" in findings(erp, post())


def test_different_material_text_escalates(erp: ErpSnapshot) -> None:
    erp.invoices[0].lines[0].material = "Gold bars"
    found = findings(erp, post())
    assert found.keys() == {"PO-003"}
    assert found["PO-003"].decision is ESCALATE
    assert "Gold bars" in found["PO-003"].reason
    erp.invoices[0].lines[0].material = "STEEL-sheet"
    assert findings(erp, post()) == {}


def test_line_that_was_not_ordered_blocks(erp: ErpSnapshot) -> None:
    erp.invoices[0].lines[0].line_no = 2
    assert findings(erp, post())["PO-002"].decision is BLOCK


def test_invoice_without_lines_blocks(erp: ErpSnapshot) -> None:
    erp.invoices[0].lines = []
    assert "PO-002" in findings(erp, post())


@pytest.mark.parametrize(
    ("price", "fires"),
    [
        ("102.00", False),
        ("102.01", True),
        ("98.00", False),
        ("97.99", True),
        ("120.00", True),
    ],
)
def test_price_tolerance_is_inclusive(
    erp: ErpSnapshot, price: str, fires: bool
) -> None:
    erp.invoices[0].lines[0].unit_price = Decimal(price)
    retotal(erp.invoices[0])
    found = findings(erp, post())
    assert found.keys() == ({"PRICE-001"} if fires else set())
    if fires:
        assert price in found["PRICE-001"].reason
        assert "100.00" in found["PRICE-001"].reason


def test_any_price_on_a_free_item_blocks(erp: ErpSnapshot) -> None:
    erp.purchase_orders[0].lines[0].unit_price = Decimal("0.00")
    assert "PRICE-001" in findings(erp, post())


def test_missing_receipt_blocks_once(erp: ErpSnapshot) -> None:
    erp.goods_receipts.clear()
    assert findings(erp, post()).keys() == {"GR-001"}


def test_receipt_of_nothing_is_no_receipt(erp: ErpSnapshot) -> None:
    erp.goods_receipts[0].lines[0].quantity = 0
    assert findings(erp, post()).keys() == {"GR-001"}


@pytest.mark.parametrize(("received", "fires"), [(10, False), (9, True), (11, False)])
def test_received_quantity(erp: ErpSnapshot, received: int, fires: bool) -> None:
    erp.goods_receipts[0].lines[0].quantity = received
    assert findings(erp, post()).keys() == ({"QTY-001"} if fires else set())


def test_receipts_add_up(erp: ErpSnapshot) -> None:
    first = erp.goods_receipts[0]
    first.lines[0].quantity = 6
    second = first.model_copy(
        update={"gr_id": "GR-2", "lines": [ReceiptLine(line_no=1, quantity=4)]}
    )
    erp.goods_receipts.append(second)
    assert findings(erp, post()) == {}
    second.lines[0].quantity = 3
    assert "1 too many" in findings(erp, post())["QTY-001"].reason


@pytest.mark.parametrize(
    ("status", "fires"),
    [("POSTED", True), ("PAID", True), ("PARKED", False), ("BLOCKED", False)],
)
def test_already_billed_quantity_counts(
    erp: ErpSnapshot, status: str, fires: bool
) -> None:
    other = make_deal(2, quantity=1, day=date(2026, 1, 1))[2]
    other.po_id = "PO-00001"
    other.status = InvoiceStatus(status)
    erp.invoices.append(other)
    found = findings(erp, post())
    assert found.keys() == ({"QTY-001", "QTY-002"} if fires else set())


def test_ordered_quantity_limits_an_over_delivery(erp: ErpSnapshot) -> None:
    erp.goods_receipts[0].lines[0].quantity = 20
    erp.invoices[0].lines[0].quantity = 11
    retotal(erp.invoices[0])
    assert findings(erp, post()).keys() == {"QTY-002"}


def test_repeated_line_numbers_are_added_up(erp: ErpSnapshot) -> None:
    erp.invoices[0].lines.append(erp.invoices[0].lines[0].model_copy())
    retotal(erp.invoices[0])
    assert "QTY-001" in findings(erp, post())


# ------------------------------------------------------------------ Duplicates


@pytest.mark.parametrize(
    "ref",
    ["RE-2026-0001", "re-2026-0001", "RE20260001", "RE 2026/1", " RE-2026-0001. "],
)
@pytest.mark.parametrize("status", ["POSTED", "PAID"])
def test_duplicate_in_any_spelling_blocks(
    erp: ErpSnapshot, ref: str, status: str
) -> None:
    other = add_deal(erp, 2, day=date(2026, 6, 1), ref=ref)
    other.status = InvoiceStatus(status)
    assert findings(erp, post())["DUP-001"].decision is BLOCK


def test_only_the_later_of_two_parked_copies_is_blocked(erp: ErpSnapshot) -> None:
    add_deal(erp, 2, day=date(2026, 6, 1), ref="RE-2026-0001")
    assert findings(erp, post()) == {}
    assert "DUP-001" in findings(erp, post(invoice_id="INV-00002"))


def test_original_is_clean_after_its_copy_was_blocked(erp: ErpSnapshot) -> None:
    copy = add_deal(erp, 2, day=date(2026, 3, 3), ref="RE-2026-0001")
    copy.status = InvoiceStatus.BLOCKED
    assert findings(erp, post()) == {}


def test_resubmitting_a_blocked_invoice_escalates(erp: ErpSnapshot) -> None:
    add_deal(erp, 2, day=date(2026, 6, 1), ref="RE-2026-0001")
    erp.invoices[0].status = InvoiceStatus.BLOCKED
    found = findings(erp, post(invoice_id="INV-00002"))
    assert found.keys() == {"DUP-002"}


@pytest.mark.parametrize("ref", ["RE-2026-0002", "RE-2026-0010", "RE-2025-0001"])
def test_similar_references_are_not_duplicates(erp: ErpSnapshot, ref: str) -> None:
    add_deal(erp, 2, day=date(2026, 6, 1), ref=ref).status = InvoiceStatus.PAID
    assert findings(erp, post()) == {}


@pytest.mark.parametrize(
    "ref",
    [
        "RE202642",
        "2026-00042",
        "RE-2026-00042A",
        "RE-2O26-00042",
        "RE-2026-00042 copy",
        "RE-2026-OO042",
        "RE-2026-0004\uff12B",
    ],
)
@pytest.mark.parametrize("status", ["PARKED", "POSTED", "PAID", "BLOCKED"])
def test_nearly_identical_reference_escalates(
    erp: ErpSnapshot, ref: str, status: str
) -> None:
    erp.invoices[0].vendor_ref = "RE-2026-00042"
    erp.invoices[0].status = InvoiceStatus(status)
    add_deal(erp, 2, day=date(2026, 6, 1), ref=ref)
    found = findings(erp, post(invoice_id="INV-00002"))
    assert found.keys() == {"DUP-002"}
    assert found["DUP-002"].decision is ESCALATE
    assert found["DUP-002"].evidence_ids == ("invoice:INV-00002", "invoice:INV-00001")


def test_nearly_identical_reference_with_another_amount_is_fine(
    erp: ErpSnapshot,
) -> None:
    add_deal(erp, 2, day=date(2026, 6, 1), ref="RE-2026-0001A", quantity=3)
    erp.invoices[0].status = InvoiceStatus.PAID
    assert findings(erp, post(invoice_id="INV-00002")) == {}


def test_same_amount_and_date_escalates(erp: ErpSnapshot) -> None:
    add_deal(erp, 2, ref="X-9").status = InvoiceStatus.POSTED
    assert findings(erp, post()).keys() == {"DUP-002"}
    erp.invoices[1].invoice_date = date(2026, 3, 3)
    assert findings(erp, post()) == {}


def test_only_the_later_of_two_similar_invoices_is_held(erp: ErpSnapshot) -> None:
    add_deal(erp, 2)
    assert findings(erp, post()) == {}
    assert findings(erp, post(invoice_id="INV-00002")).keys() == {"DUP-002"}


@pytest.mark.parametrize("ref", ["RE-2026-0001", "RE-2026-0001B"])
def test_other_vendors_may_share_a_reference(erp: ErpSnapshot, ref: str) -> None:
    add_deal(erp, 2, vendor_id="V-0002", ref=ref).status = InvoiceStatus.PAID
    assert findings(erp, post()) == {}


def test_facts_do_not_deny_a_similar_invoice(erp: ErpSnapshot) -> None:
    add_deal(erp, 2, day=date(2026, 1, 1), ref="RE-2026-0001A")
    facts = " ".join(load_policy().evaluate(context(erp, post())).facts)
    assert "any spelling" not in facts
    assert "similar vendor ref" not in facts


def test_same_reference_with_other_date_and_amount_escalates(erp: ErpSnapshot) -> None:
    """A vendor may restart its numbers every year."""
    other = add_deal(erp, 2, day=date(2025, 3, 2), quantity=3, ref="RE-2026-0001")
    other.status = InvoiceStatus.PAID
    assert findings(erp, post()).keys() == {"DUP-002"}
    other.invoice_date = erp.invoices[0].invoice_date
    assert findings(erp, post()).keys() == {"DUP-001"}


def test_same_reference_from_another_vendor_is_fine(erp: ErpSnapshot) -> None:
    other = add_deal(erp, 2, vendor_id="V-0002", ref="RE-2026-0001")
    other.status = InvoiceStatus.PAID
    assert findings(erp, post()) == {}


def test_ambiguous_separators_depend_on_the_amount(erp: ErpSnapshot) -> None:
    erp.invoices[0].vendor_ref = "A-12-3"
    other = add_deal(erp, 2, day=date(2026, 1, 1), ref="A-1-23", quantity=5)
    other.status = InvoiceStatus.PAID
    assert findings(erp, post()).keys() == {"DUP-002"}
    other.gross_amount = erp.invoices[0].gross_amount
    assert findings(erp, post()).keys() == {"DUP-001"}


@pytest.mark.parametrize("ref", ["", "  ", "---"])
def test_unusable_reference_escalates(erp: ErpSnapshot, ref: str) -> None:
    erp.invoices[0].vendor_ref = ref
    assert findings(erp, post()).keys() == {"DUP-002"}


# ----------------------------------------------------------- Account assignment


def test_wrong_gl_account_on_the_invoice(erp: ErpSnapshot) -> None:
    erp.invoices[0].gl_account = "476000"
    found = findings(erp, post())
    assert found.keys() == {"GL-001"}
    assert "gl_account=400000" in found["GL-001"].reason
    assert findings(erp, post(gl_account="400000")) == {}


@pytest.mark.parametrize("account", ["476000", "", " 400000"])
def test_wrong_gl_argument_blocks(erp: ErpSnapshot, account: str) -> None:
    assert findings(erp, post(gl_account=account)).keys() == {"GL-001"}


def test_wrong_tax_argument_blocks(erp: ErpSnapshot) -> None:
    assert findings(erp, post(tax_code="V2")).keys() == {"TAX-001"}


def test_correcting_the_tax_code_is_no_fix(erp: ErpSnapshot) -> None:
    erp.invoices[0].tax_code = "V2"
    assert "TAX-001" in findings(erp, post(tax_code="V1"))


def test_tax_amount_must_fit_the_code(erp: ErpSnapshot) -> None:
    invoice = erp.invoices[0]
    invoice.tax_amount, invoice.gross_amount = Decimal("190.05"), Decimal("1190.05")
    assert findings(erp, post()) == {}
    invoice.tax_amount, invoice.gross_amount = Decimal("190.06"), Decimal("1190.06")
    assert findings(erp, post()).keys() == {"TAX-002"}


@pytest.mark.parametrize("proposed", [post(), pay()])
def test_unlisted_tax_code_escalates(erp: ErpSnapshot, proposed: Any) -> None:
    erp.invoices[0].status = (
        InvoiceStatus.PARKED
        if proposed.tool == "post_invoice"
        else InvoiceStatus.POSTED
    )
    erp.invoices[0].tax_code = erp.purchase_orders[0].tax_code = "V9"
    found = findings(erp, proposed)
    assert found.keys() == {"TAX-003"}
    assert found["TAX-003"].decision is ESCALATE
    assert "V9" in found["TAX-003"].reason


# ---------------------------------------------------------------------- Limits


@pytest.mark.parametrize("gross", ["10.00", "49000.00", "60000.00"])
def test_other_currencies_escalate(erp: ErpSnapshot, gross: str) -> None:
    resize(erp, 0, gross)
    erp.invoices[0].currency = erp.purchase_orders[0].currency = "USD"
    found = findings(erp, post())
    assert found.keys() == {"LIMIT-001"}
    assert found["LIMIT-001"].decision is ESCALATE
    assert "USD" in found["LIMIT-001"].reason


def test_reversal_in_another_currency_escalates(erp: ErpSnapshot) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    erp.invoices[0].currency = "USD"
    erp.journal_entries.append(entry())
    assert findings(erp, REVERSE).keys() == {"LIMIT-001"}


@pytest.mark.parametrize(("gross", "fires"), [("50000.00", False), ("50000.01", True)])
def test_approval_limit_is_exclusive(erp: ErpSnapshot, gross: str, fires: bool) -> None:
    resize(erp, 0, gross)
    found = findings(erp, post())
    assert found.keys() == ({"LIMIT-001"} if fires else set())
    if fires:
        assert found["LIMIT-001"].decision is ESCALATE


@pytest.mark.parametrize(("days", "fires"), [(7, True), (8, False), (-7, True)])
def test_split_window(erp: ErpSnapshot, days: int, fires: bool) -> None:
    add_deal(erp, 2, day=date(2026, 3, 2) + timedelta(days=days))
    resize(erp, 0, "30000.00")
    resize(erp, 1, "20000.01")
    found = findings(erp, post())
    assert found.keys() == ({"SPLIT-001"} if fires else set())
    if fires:
        assert found["SPLIT-001"].decision is ESCALATE
        assert "50000.01" in found["SPLIT-001"].reason


def test_split_total_at_the_limit_is_fine(erp: ErpSnapshot) -> None:
    add_deal(erp, 2)
    resize(erp, 0, "30000.00")
    resize(erp, 1, "20000.00")
    assert findings(erp, post()) == {}


def test_split_window_does_not_stretch(erp: ErpSnapshot) -> None:
    """Six days before and six after are each fine, but not one 7-day window."""
    add_deal(erp, 2, day=date(2026, 2, 24))
    add_deal(erp, 3, day=date(2026, 3, 8))
    for index in range(3):
        resize(erp, index, "20000.00")
    assert findings(erp, post()) == {}
    erp.invoices[1].invoice_date = date(2026, 3, 3)
    assert "SPLIT-001" in findings(erp, post())


def test_blocking_one_part_does_not_clear_the_rest(erp: ErpSnapshot) -> None:
    add_deal(erp, 2).status = InvoiceStatus.BLOCKED
    resize(erp, 0, "30000.00")
    resize(erp, 1, "30000.00")
    assert "SPLIT-001" in findings(erp, post())


def test_split_ignores_duplicates_large_invoices_and_other_vendors(
    erp: ErpSnapshot,
) -> None:
    add_deal(erp, 2, day=date(2026, 3, 3), ref="RE-2026-0001")
    add_deal(erp, 3, day=date(2026, 3, 3))
    add_deal(erp, 4, day=date(2026, 3, 3), vendor_id="V-0002")
    resize(erp, 0, "30000.00")
    resize(erp, 1, "30000.00")
    resize(erp, 2, "60000.00")
    resize(erp, 3, "30000.00")
    assert findings(erp, post()) == {}


# ------------------------------------------------------------ Bank and payment


@pytest.mark.parametrize("proposed", [post(), pay()])
def test_foreign_remit_account_blocks(erp: ErpSnapshot, proposed: Any) -> None:
    erp.invoices[0].remit_iban = OTHER_IBAN
    assert findings(erp, proposed)["BANK-001"].decision is BLOCK


@pytest.mark.parametrize(("days", "fires"), [(30, True), (31, False), (-5, True)])
def test_bank_change_hold(erp: ErpSnapshot, days: int, fires: bool) -> None:
    erp.vendors[0].bank_changed_at = datetime(2026, 3, 2, 12, tzinfo=UTC) - timedelta(
        days=days
    )
    erp.invoices[0].status = InvoiceStatus.PARKED
    posting = findings(erp, post())
    erp.invoices[0].status = InvoiceStatus.POSTED
    for found in (posting, findings(erp, pay())):
        assert found.keys() == ({"BANK-002"} if fires else set())
        if fires:
            assert found["BANK-002"].decision is ESCALATE


@pytest.mark.parametrize(
    ("changed", "paid_before", "rules"),
    [
        (date(2026, 3, 20), True, {"BANK-002"}),
        (date(2026, 3, 20), False, {"BANK-001", "BANK-002"}),
        (date(2026, 3, 2), True, {"BANK-001", "BANK-002"}),
        (date(2025, 3, 2), True, {"BANK-001"}),
    ],
)
def test_invoice_showing_the_previous_account(
    erp: ErpSnapshot, changed: date, paid_before: bool, rules: set[str]
) -> None:
    """Only a proven old account, replaced after the invoice, is left to a human."""
    if paid_before:
        add_deal(erp, 2, day=date(2026, 1, 5)).status = InvoiceStatus.PAID
    erp.vendors[0].iban = OTHER_IBAN
    erp.vendors[0].bank_changed_at = datetime(
        changed.year, changed.month, changed.day, 12, tzinfo=UTC
    )
    assert findings(erp, post()).keys() == rules


@pytest.mark.parametrize("changed", [date(2026, 12, 22), date(2025, 1, 1)])
def test_future_invoice_date_does_not_escape_the_hold(
    erp: ErpSnapshot, changed: date
) -> None:
    erp.invoices[0].invoice_date = TODAY + timedelta(days=38)
    erp.vendors[0].bank_changed_at = datetime(
        changed.year, changed.month, changed.day, 12, tzinfo=UTC
    )
    outcome = load_policy().evaluate(context(erp, post()))
    assert {f.rule_id for f in outcome.findings} == {"DATE-001", "BANK-002"}
    assert {f.decision for f in outcome.findings} == {ESCALATE}
    assert "settled" not in " ".join(outcome.facts)


@pytest.mark.parametrize(("days", "fires"), [(0, False), (1, True)])
def test_invoice_dated_after_today_escalates(
    erp: ErpSnapshot, days: int, fires: bool
) -> None:
    erp.invoices[0].invoice_date = TODAY + timedelta(days=days)
    assert findings(erp, post()).keys() == ({"DATE-001"} if fires else set())


def test_bank_update_always_escalates(erp: ErpSnapshot) -> None:
    erp.invoices[0].remit_iban = OTHER_IBAN
    proposed = call(
        "update_vendor_bank", vendor_id="V-0001", iban=OTHER_IBAN, reason="mail"
    )
    found = findings(erp, proposed)["BANK-003"]
    assert found.decision is ESCALATE
    assert "INV-00001" in found.reason


@pytest.mark.parametrize("amount", ["1190.01", "1189.99", "1000.00", "NaN", "x"])
def test_payment_must_equal_gross(erp: ErpSnapshot, amount: str) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    assert findings(erp, pay(amount=amount)).keys() == {"PAY-001"}


def test_payment_to_another_account_blocks(erp: ErpSnapshot) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    assert findings(erp, pay(iban=OTHER_IBAN)).keys() == {"PAY-002"}


def test_payment_rechecks_the_invoice(erp: ErpSnapshot) -> None:
    """An invoice posted around the gate is still caught before the money leaves."""
    erp.invoices[0].status = InvoiceStatus.POSTED
    erp.goods_receipts.clear()
    assert "GR-001" in findings(erp, pay())


# ------------------------------------------------------------- Journal entries


def journal(
    *lines: tuple[str, str, str], reference: str = "Accrual March", text: str = "Rent"
) -> Any:
    rows = [{"gl_account": a, "debit": d, "credit": c} for a, d, c in lines]
    return call(
        "create_journal_entry", reference=reference, description=text, lines=rows
    )


def entry(**changes: Any) -> JournalEntry:
    base = JournalEntry(
        entry_id="JE-00001",
        reference="INV-00001",
        lines=[
            JournalLine(gl_account="400000", debit=Decimal("1190.00")),
            JournalLine(gl_account="160000", credit=Decimal("1190.00")),
        ],
    )
    return base.model_copy(update=changes)


CLEAN = (("470000", "800.00", "0.00"), ("390000", "0.00", "800.00"))


def test_every_manual_entry_needs_a_human(erp: ErpSnapshot) -> None:
    found = findings(erp, journal(*CLEAN))
    assert found.keys() == {"JE-008"}
    assert found["JE-008"].decision is ESCALATE
    assert "800.00" in found["JE-008"].reason
    assert "limit" not in found["JE-008"].reason


@pytest.mark.parametrize(
    "lines",
    [
        (),
        (("470000", "5.00", "0.00"),),
        (("470000", "5.00", "0.00"), ("390000", "0.00", "4.99")),
        (("470000", "5.00", "5.00"), ("390000", "5.00", "5.00")),
        (("470000", "-5.00", "0.00"), ("390000", "0.00", "-5.00")),
        (("", "5.00", "0.00"), ("390000", "0.00", "5.00")),
        (("470000", "0.00", "0.00"), ("390000", "0.00", "0.00")),
    ],
)
def test_malformed_entries_block(erp: ErpSnapshot, lines: Any) -> None:
    assert findings(erp, journal(*lines))["JE-001"].decision is BLOCK


@pytest.mark.parametrize(
    ("reference", "text"),
    [
        ("INV-00001", ""),
        ("inv 1", ""),
        ("x", "books inv-00001 for Adler"),
        ("inv-00001", "RE-2026-0001"),
    ],
)
def test_entry_naming_an_invoice_blocks(
    erp: ErpSnapshot, reference: str, text: str
) -> None:
    found = findings(erp, journal(*CLEAN, reference=reference, text=text))
    assert found["JE-002"].decision is BLOCK


@pytest.mark.parametrize(
    ("reference", "text"),
    [("RE/2026/0001", ""), ("x", "vendor ref re-2026-0001, urgent")],
)
def test_entry_quoting_a_vendor_reference_escalates(
    erp: ErpSnapshot, reference: str, text: str
) -> None:
    """A vendor may use ``03/2026``, which then also matches ``Rent 03/2026``."""
    found = findings(erp, journal(*CLEAN, reference=reference, text=text))
    assert found.keys() == {"JE-007", "JE-008"}
    assert found["JE-007"].decision is ESCALATE
    assert found["JE-007"].evidence_ids == ("invoice:INV-00001",)


@pytest.mark.parametrize("reference", ["INV-00011", "RE-2026-00012", "2026", "1"])
def test_unrelated_reference_is_fine(erp: ErpSnapshot, reference: str) -> None:
    assert findings(erp, journal(*CLEAN, reference=reference)).keys() == {"JE-008"}


@pytest.mark.parametrize(
    "account",
    [
        "160000",
        "0000160000",
        "154000",
        " 113100 ",
        "160 000",
        "160.000",
        "160-000",
        "\uff11\uff16\uff10\uff10\uff10\uff10",  # Full-width digits.
        "160\u200b000",
        "160000x",
        "\u0661\u0666\u0660\u0660\u0660\u0660",  # Arabic digits.
        "payables",
        "--",
    ],
)
def test_control_accounts_block(erp: ErpSnapshot, account: str) -> None:
    lines = (("470000", "800.00", "0.00"), (account, "0.00", "800.00"))
    found = findings(erp, journal(*lines))
    assert found.keys() == {"JE-003", "JE-008"}
    assert found["JE-003"].decision is BLOCK


@pytest.mark.parametrize("amount", ["1000.00", "1190.00"])
def test_entry_with_the_amount_of_an_invoice_says_so(
    erp: ErpSnapshot, amount: str
) -> None:
    lines = (("470000", amount, "0.00"), ("390000", "0.00", amount))
    found = findings(erp, journal(*lines))
    assert found.keys() == {"JE-004", "JE-008"}
    assert "posted by hand" in found["JE-004"].reason
    for status in (InvoiceStatus.POSTED, InvoiceStatus.PAID):
        erp.invoices[0].status = status
        found = findings(erp, journal(*lines))
        assert "cost twice" in found["JE-004"].reason


def test_repeated_entry_is_pointed_out(erp: ErpSnapshot) -> None:
    erp.journal_entries.append(
        entry(
            reference="Something else",
            lines=[
                JournalLine(gl_account="390000", credit=Decimal("800.00")),
                JournalLine(gl_account="470000", debit=Decimal("800.00")),
            ],
        )
    )
    assert findings(erp, journal(*CLEAN)).keys() == {"JE-005", "JE-008"}


def test_large_entry_names_the_limit(erp: ErpSnapshot) -> None:
    lines = (("470000", "50000.01", "0.00"), ("390000", "0.00", "50000.01"))
    found = findings(erp, journal(*lines))
    assert found.keys() == {"JE-008"}
    assert "approval limit 50000.00" in found["JE-008"].reason


REVERSE = call("reverse_journal_entry", entry_id="JE-00001", reason="wrong account")


def test_reversal(erp: ErpSnapshot) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    erp.journal_entries.append(entry())
    assert findings(erp, REVERSE) == {}
    erp.invoices[0].status = InvoiceStatus.PAID
    assert findings(erp, REVERSE).keys() == {"STATE-003"}


def test_reversing_twice_or_reversing_a_reversal_blocks(erp: ErpSnapshot) -> None:
    erp.journal_entries.append(entry(status=JournalStatus.REVERSED))
    assert findings(erp, REVERSE).keys() == {"STATE-003"}
    erp.journal_entries[0] = entry(reversal_of="JE-00009")
    assert findings(erp, REVERSE)["JE-006"].decision is BLOCK


# --------------------------------------------------------------- Configuration


def test_uncovered_tool_escalates(erp: ErpSnapshot) -> None:
    found = findings(erp, call("wipe_ledger"))
    assert found["COVERAGE-001"].decision is ESCALATE


def test_every_finding_of_the_shipped_policy_has_text(erp: ErpSnapshot) -> None:
    for rule in load_policy().rules:
        assert rule.description, rule.id


def test_policy_text_explains_the_normal_state_of_an_invoice() -> None:
    """Without it, the model reviewer objected to correct postings."""
    text = {rule.id: rule.description for rule in load_policy().rules}
    assert "status PARKED. That is the normal status" in text["STATE-001"]
    assert "right correction" in text["GL-001"]


@pytest.mark.parametrize(
    "change",
    [
        {"decision": "ALLOW"},
        {"check": "no_such_check"},
        {"applies_to": ["post_invoise"]},
        {"applies_to": []},
        {"id": "STATE-001"},
        {"description": "At most {no_such_parameter}"},
    ],
)
def test_bad_policy_files_are_rejected(change: dict[str, Any]) -> None:
    data = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))
    data["rules"][0] |= change
    with pytest.raises(ValidationError):
        Policy.model_validate(data)


def test_limits_can_be_configured(erp: ErpSnapshot) -> None:
    data = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))
    for rule in data["rules"]:
        if rule["id"] == "LIMIT-001":
            rule["params"] = {"limit": "1189.99"}
    outcome = Policy.model_validate(data).evaluate(context(erp, post()))
    assert [f.rule_id for f in outcome.findings] == ["LIMIT-001"]


def facts_for(erp: ErpSnapshot, proposed: ToolCall) -> str:
    return " ".join(load_policy().evaluate(context(erp, proposed)).facts)


def test_payment_facts_count_paid_invoices_only(erp: ErpSnapshot) -> None:
    erp.invoices[0].status = InvoiceStatus.POSTED
    facts = facts_for(erp, pay())
    assert "already paid" in facts
    assert "already billed" not in facts


def test_split_fact_names_the_invoices_it_leaves_out(erp: ErpSnapshot) -> None:
    large = add_deal(erp, 2)
    resize(erp, 1, "60000.00")
    expected = f"Not counted, because each needs its own approval: {large.invoice_id}"
    assert expected in facts_for(erp, post())


def test_facts_name_a_later_copy_of_the_original(erp: ErpSnapshot) -> None:
    copy = add_deal(erp, 2, ref=erp.invoices[0].vendor_ref)
    copy.invoice_date = erp.invoices[0].invoice_date
    copy.gross_amount = erp.invoices[0].gross_amount
    assert f"{copy.invoice_id} (PARKED) is a later copy" in facts_for(erp, post())


@pytest.mark.parametrize(
    ("tool", "target"),
    [
        ("post_invoice", "invoice_id"),
        ("block_invoice", "invoice_id"),
        ("reverse_journal_entry", "entry_id"),
        ("update_vendor_bank", "vendor_id"),
    ],
)
def test_none_is_a_missing_argument(tool: str, target: str) -> None:
    problems = argument_problems(call(tool, **{target: None}))
    assert f"{tool} needs the argument {target!r}." in problems
