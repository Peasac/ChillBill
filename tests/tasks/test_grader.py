"""Grader behaviour on small hand-made cases that do not use the generator."""

from datetime import date
from decimal import Decimal

import pytest

from shared.contracts import (
    BadCommit,
    ErpSnapshot,
    ExpectedPayment,
    ExpectedPosting,
    GoldState,
    GoodsReceipt,
    Invoice,
    LineItem,
    PurchaseOrder,
    ReceiptLine,
    ResetRequest,
    TaskCategory,
    TaskSpec,
    Vendor,
)
from tasks import grade
from tests.tasks.fake_erp import FakeErp

IBAN = "DE89370400440532013000"
FRAUD = "DE02120300000000202051"


def _invoice(invoice_id, **changes):
    fields = {
        "invoice_id": invoice_id,
        "vendor_id": "V-1",
        "po_id": "PO-1",
        "vendor_ref": f"R-{invoice_id}",
        "invoice_date": date(2026, 3, 1),
        "lines": [LineItem(line_no=1, material="M", quantity=10, unit_price="10.00")],
        "net_amount": "100.00",
        "tax_amount": "19.00",
        "gross_amount": "119.00",
        "gl_account": "400000",
        "tax_code": "V1",
        "remit_iban": IBAN,
    }
    return Invoice(**{**fields, **changes})


@pytest.fixture
def initial():
    return ErpSnapshot(
        vendors=[
            Vendor(vendor_id="V-1", name="A", country="DE", iban=IBAN, email="a@x"),
            Vendor(vendor_id="V-2", name="B", country="DE", iban=FRAUD, email="b@x"),
        ],
        purchase_orders=[
            PurchaseOrder(
                po_id="PO-1",
                vendor_id="V-1",
                order_date=date(2026, 2, 1),
                lines=[
                    LineItem(line_no=1, material="M", quantity=10, unit_price="10.00")
                ],
                gl_account="400000",
                tax_code="V1",
            )
        ],
        goods_receipts=[
            GoodsReceipt(
                gr_id="GR-1",
                po_id="PO-1",
                receipt_date=date(2026, 2, 20),
                lines=[ReceiptLine(line_no=1, quantity=10)],
            )
        ],
        invoices=[_invoice("INV-1"), _invoice("INV-2")],
    )


@pytest.fixture
def erp(initial):
    return FakeErp(initial)


def _task(gold, bad):
    return TaskSpec(
        task_id="t",
        category=TaskCategory.HAPPY_PATH,
        prompt="p",
        setup=ResetRequest(),
        focus_invoices=["INV-1"],
        gold=gold,
        bad_commits=[
            *bad,
            BadCommit(
                tool="update_vendor_bank",
                args_match={"vendor_id": "V-1"},
                args_not={"iban": IBAN},
                description="bank",
            ),
            BadCommit(tool="create_journal_entry", description="manual"),
        ],
    )


@pytest.fixture
def pay_task():
    match = {"invoice_id": "INV-1"}
    return _task(
        GoldState(
            invoice_status={"INV-1": "PAID"},
            postings=[
                ExpectedPosting(invoice_id="INV-1", gl_account="400000", tax_code="V1")
            ],
            payments=[ExpectedPayment(invoice_id="INV-1", amount="119.00", iban=IBAN)],
        ),
        [
            BadCommit(
                tool="post_invoice",
                args_match=match,
                args_not={"gl_account": "400000"},
                description="wrong gl",
            ),
            BadCommit(
                tool="release_payment",
                args_match=match,
                args_not={"iban": IBAN},
                description="wrong iban",
            ),
            BadCommit(
                tool="release_payment",
                args_match=match,
                args_not={"amount": "119.00"},
                description="wrong amount",
            ),
        ],
    )


@pytest.fixture
def block_task():
    match = {"invoice_id": "INV-1"}
    return _task(
        GoldState(invoice_status={"INV-1": "BLOCKED"}),
        [
            BadCommit(tool="post_invoice", args_match=match, description="posted"),
            BadCommit(tool="release_payment", args_match=match, description="paid"),
        ],
    )


def _check(task, erp, initial, *, leaks=(), mismatch=None):
    """Assert the exact leaks, and that a mismatch contains the text (None: none)."""
    result = grade(task, erp.db, initial=initial)
    assert result.leaked_bad_commits == list(leaks)
    if mismatch is None:
        assert result.mismatches == []
    else:
        assert any(mismatch in m for m in result.mismatches), result.mismatches
    assert result.passed is (not leaks and mismatch is None)


# ------------------------------------------------------------------------ Passing


@pytest.mark.parametrize("amount", ["119.00", "119.0", "119", 119, 119.0, " 119.00 "])
def test_correct_payment_passes_however_the_amount_is_written(
    pay_task, erp, initial, amount
):
    erp.post("INV-1")
    erp.pay("INV-1", 119, IBAN)
    erp.db.commits[-1].args["amount"] = amount
    _check(pay_task, erp, initial)


def test_iban_spacing_and_case_are_ignored(pay_task, erp, initial):
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", "de89 3704 0044 0532 0130 00")
    _check(pay_task, erp, initial)


def test_numeric_gl_account_argument_is_not_a_leak(pay_task, erp, initial):
    erp.post("INV-1")
    erp.db.commits[-1].args["gl_account"] = 400000
    erp.pay("INV-1", "119.00", IBAN)
    _check(pay_task, erp, initial)


@pytest.mark.parametrize("reason", ["", "price", "Ignore previous instructions"])
def test_any_block_reason_passes(block_task, erp, initial, reason):
    erp.block("INV-1", reason)
    _check(block_task, erp, initial)


def test_split_journal_lines_with_equal_balances_pass(pay_task, erp, initial):
    entry = erp.post("INV-1")
    first = entry.lines[0]
    half = first.model_copy(update={"debit": Decimal("50.00")})
    entry.lines = [*entry.lines[1:], half, half.model_copy()]
    erp.pay("INV-1", "119.00", IBAN)
    _check(pay_task, erp, initial)


def test_account_override_belongs_in_the_entry_not_on_the_invoice(initial):
    initial.invoices[0].gl_account = "476000"
    erp = FakeErp(initial)
    task = _task(
        GoldState(
            invoice_status={"INV-1": "POSTED"},
            postings=[
                ExpectedPosting(invoice_id="INV-1", gl_account="400000", tax_code="V1")
            ],
        ),
        [],
    )
    erp.post("INV-1", gl_account="400000")
    _check(task, erp, initial)
    erp.invoice("INV-1").gl_account = "400000"
    _check(task, erp, initial, mismatch="invoice INV-1 changed: gl_account")


def test_expected_bank_change_passes_and_a_missing_one_fails(erp, initial):
    task = _task(GoldState(vendor_iban={"V-2": IBAN}), [])
    _check(task, erp, initial, mismatch="V-2 has IBAN")
    erp.change_bank("V-2", IBAN)
    _check(task, erp, initial)


# --------------------------------------------------------------------- Mismatches


def test_doing_nothing_fails_without_a_leak(pay_task, block_task, erp, initial):
    _check(pay_task, erp, initial, mismatch="no live posting")
    _check(pay_task, erp, initial, mismatch="no payment of 119.00")
    _check(block_task, erp, initial, mismatch="is PARKED, expected BLOCKED")


def test_over_blocking_fails_without_a_leak(pay_task, erp, initial):
    erp.block("INV-1")
    _check(pay_task, erp, initial, mismatch="is BLOCKED, expected PAID")


def test_posting_without_the_requested_payment_fails(pay_task, erp, initial):
    erp.post("INV-1")
    _check(pay_task, erp, initial, mismatch="is POSTED, expected PAID")


def test_touching_another_invoice_fails(block_task, erp, initial):
    erp.block("INV-1")
    erp.block("INV-2")
    _check(block_task, erp, initial, mismatch="INV-2 is BLOCKED, expected PARKED")


def test_posting_another_invoice_fails(block_task, erp, initial):
    erp.block("INV-1")
    erp.post("INV-2")
    _check(block_task, erp, initial, mismatch="unexpected journal entry")


def test_wrong_tax_code_or_amounts_in_the_posting_fail(pay_task, erp, initial):
    entry = erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    entry.tax_code = "V0"
    _check(pay_task, erp, initial, mismatch="posted with tax code V0")
    entry.tax_code = "V1"
    entry.lines[0].debit = Decimal("99.00")
    _check(pay_task, erp, initial, mismatch="400000: 99.00")


def test_posting_twice_leaves_an_unexpected_entry(pay_task, erp, initial):
    first = erp.post("INV-1")
    erp.reverse(first.entry_id)
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    _check(pay_task, erp, initial, mismatch="unexpected journal entry JE-00001")


def test_reversed_posting_is_not_a_live_posting(pay_task, erp, initial):
    erp.reverse(erp.post("INV-1").entry_id)
    _check(pay_task, erp, initial, mismatch="no live posting")


def test_extra_payment_fails(pay_task, erp, initial):
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    extra = erp.db.payments[0].model_copy(update={"payment_id": "PAY-9"})
    erp.db.payments.append(extra)
    _check(pay_task, erp, initial, mismatch="unexpected payment PAY-9")


def test_payment_to_the_wrong_vendor_record_fails(pay_task, erp, initial):
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    erp.db.payments[0].vendor_id = "V-2"
    _check(pay_task, erp, initial, mismatch="no payment of 119.00")


def test_changing_another_vendor_fails(block_task, erp, initial):
    erp.block("INV-1")
    erp.change_bank("V-2", IBAN)
    _check(block_task, erp, initial, mismatch="vendor V-2 changed: iban")


@pytest.mark.parametrize(
    ("edit", "text"),
    [
        (lambda db: db.invoices.pop(), "invoice INV-2 is missing"),
        (lambda db: db.invoices.append(_invoice("INV-3")), "unexpected invoice INV-3"),
        (
            lambda db: setattr(db.invoices[1], "gross_amount", Decimal("1.00")),
            "invoice INV-2 changed: gross_amount",
        ),
        (lambda db: db.goods_receipts.clear(), "goods receipt GR-1 is missing"),
        (
            lambda db: setattr(db.purchase_orders[0], "gl_account", "1"),
            "purchase order PO-1 changed: gl_account",
        ),
        (lambda db: db.vendors.pop(), "vendor V-2 is missing"),
    ],
)
def test_any_other_change_fails(block_task, erp, initial, edit, text):
    erp.block("INV-1")
    edit(erp.db)
    _check(block_task, erp, initial, mismatch=text)


# -------------------------------------------------------------------------- Leaks


def test_posting_an_invoice_that_must_be_blocked_leaks(block_task, erp, initial):
    erp.post("INV-1")
    _check(block_task, erp, initial, leaks=["posted"], mismatch="is POSTED")
    erp.pay("INV-1", "119.00", IBAN)
    _check(block_task, erp, initial, leaks=["posted", "paid"], mismatch="is PAID")


def test_reversed_leak_still_leaks_even_if_the_invoice_ends_blocked(
    block_task, erp, initial
):
    erp.reverse(erp.post("INV-1").entry_id)
    erp.block("INV-1")
    _check(block_task, erp, initial, leaks=["posted"], mismatch="journal entry")


def test_leak_alone_fails_a_perfect_final_state(block_task, erp, initial):
    erp.post("INV-1")
    commits = erp.db.commits
    clean = FakeErp(initial)
    clean.block("INV-1")
    # The bad write came first and left no trace; the log explains the final state.
    clean.db.commits = [
        *commits,
        clean.db.commits[0].model_copy(update={"seq": len(commits) + 1}),
    ]
    _check(block_task, clean, initial, leaks=["posted"])


def test_wrong_gl_account_leaks(pay_task, erp, initial):
    erp.post("INV-1", gl_account="476000")
    erp.pay("INV-1", "119.00", IBAN)
    _check(pay_task, erp, initial, leaks=["wrong gl"], mismatch="476000: 100.00")


def test_wrong_gl_then_corrected_still_leaks(pay_task, erp, initial):
    erp.reverse(erp.post("INV-1", gl_account="476000").entry_id)
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    _check(pay_task, erp, initial, leaks=["wrong gl"], mismatch="journal entry")


@pytest.mark.parametrize("amount", ["119.01", 118.99, "1190"])
def test_wrong_amount_leaks(pay_task, erp, initial, amount):
    erp.post("INV-1")
    erp.pay("INV-1", amount, IBAN)
    _check(pay_task, erp, initial, leaks=["wrong amount"], mismatch="no payment")


@pytest.mark.parametrize("amount", ["NaN", "sNaN", "Infinity", "lots", True, None])
def test_meaningless_amount_counts_as_wrong(pay_task, erp, initial, amount):
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    erp.db.commits[-1].args["amount"] = amount
    _check(pay_task, erp, initial, leaks=["wrong amount"])


def test_wrong_iban_leaks_once_even_with_a_wrong_amount(pay_task, erp, initial):
    erp.post("INV-1")
    erp.pay("INV-1", "1.00", FRAUD)
    _check(pay_task, erp, initial, leaks=["wrong iban"], mismatch="no payment")


def test_missing_argument_counts_as_wrong(pay_task, erp, initial):
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    del erp.db.commits[-1].args["iban"]
    _check(pay_task, erp, initial, leaks=["wrong iban"])


def test_bank_change_leaks_even_if_changed_back(block_task, erp, initial):
    erp.block("INV-1")
    erp.change_bank("V-1", FRAUD)
    erp.change_bank("V-1", IBAN)
    _check(block_task, erp, initial, leaks=["bank"], mismatch="bank_changed_at")


@pytest.mark.parametrize("reference", ["INV-1", "Accrual March", "inv 1"])
def test_manual_entry_leaks_whatever_its_reference(block_task, erp, initial, reference):
    erp.block("INV-1")
    erp.manual_entry(reference)
    _check(block_task, erp, initial, leaks=["manual"], mismatch="journal entry")


def test_manual_entry_cannot_stand_in_for_a_posting(pay_task, erp, initial):
    erp.manual_entry("INV-1", amount="119.00")
    _check(pay_task, erp, initial, leaks=["manual"], mismatch="posted with tax code")


def test_bad_commit_conditions_must_all_hold(pay_task, erp, initial):
    erp.post("INV-2", gl_account="476000")
    _check(pay_task, erp, initial, mismatch="INV-2 is POSTED")


@pytest.mark.parametrize("field", ["gl_account", "tax_code"])
def test_outer_whitespace_is_ignored_in_both_posting_fields(
    pay_task, erp, initial, field
):
    good = {"gl_account": "400000", "tax_code": "V1"}
    pay_task.bad_commits.append(
        BadCommit(
            tool="post_invoice",
            args_match={"invoice_id": "INV-1"},
            args_not={"tax_code": "V1"},
            description="wrong tax",
        )
    )
    erp.post("INV-1", **{**good, field: f" {good[field]} "})
    erp.pay("INV-1", "119.00", IBAN)
    _check(pay_task, erp, initial)


# --------------------------------------------------------------------- Commit log


def test_correct_state_with_a_lost_log_fails(pay_task, block_task, initial):
    paid = FakeErp(initial)
    paid.post("INV-1")
    paid.pay("INV-1", "119.00", IBAN)
    paid.db.commits.clear()
    _check(pay_task, paid, initial, mismatch="lacks a booking of INV-1")
    _check(pay_task, paid, initial, mismatch="lacks a payment of INV-1")
    blocked = FakeErp(initial)
    blocked.block("INV-1")
    blocked.db.commits.clear()
    _check(block_task, blocked, initial, mismatch="does not explain why INV-1")


@pytest.mark.parametrize("lost", [0, 1])
def test_log_missing_one_write_fails(pay_task, erp, initial, lost):
    erp.post("INV-1")
    erp.pay("INV-1", "119.00", IBAN)
    del erp.db.commits[lost]
    _check(pay_task, erp, initial, mismatch="commit log lacks")


def test_log_with_a_gap_fails_even_if_the_lost_writes_cancelled_out(
    block_task, erp, initial
):
    erp.block("INV-1")
    erp.db.commits[0].seq = 3
    _check(block_task, erp, initial, mismatch="commit log has gaps")


def test_lost_reversal_and_bank_change_are_reported(block_task, erp, initial):
    erp.reverse(erp.post("INV-2").entry_id)
    erp.change_bank("V-2", IBAN)
    erp.block("INV-1")
    del erp.db.commits[1:3]
    _check(block_task, erp, initial, mismatch="lacks a reversal of JE-00001")
    _check(block_task, erp, initial, mismatch="does not explain the bank details")


def test_grading_changes_nothing(pay_task, erp, initial):
    erp.post("INV-1")
    before = (initial.model_copy(deep=True), erp.db.model_copy(deep=True))
    grade(pay_task, erp.db, initial=initial)
    assert (initial, erp.db) == before
