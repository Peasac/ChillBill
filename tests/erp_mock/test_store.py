"""State transitions, ledger effects, atomicity and concurrency."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from typing import Any

import pytest

import erp_mock.store as store_module
from erp_mock.errors import IllegalStateError, InvalidInputError, NotFoundError
from erp_mock.seed import build_snapshot
from erp_mock.store import ErpStore
from shared.contracts import (
    ErpPatch,
    GoodsReceipt,
    InvoiceStatus,
    JournalEntry,
    JournalLine,
    JournalStatus,
    LineItem,
)

S = "s"
BASE = build_snapshot(0)
INV = next(i for i in BASE.invoices if i.tax_code == "V1")
TAX_FREE = next(i for i in BASE.invoices if i.tax_code == "V0")
ID = INV.invoice_id
AMOUNT = INV.gross_amount


def pay(store: ErpStore) -> None:
    store.release_payment(S, ID, AMOUNT, INV.remit_iban)


def balanced(amount: str = "10.00") -> list[JournalLine]:
    return [
        JournalLine(gl_account="400000", debit=Decimal(amount)),
        JournalLine(gl_account="160000", credit=Decimal(amount)),
    ]


def status(store: ErpStore) -> InvoiceStatus:
    return store.get_invoice(S, ID).status


def test_posting_creates_the_specified_entry(store: ErpStore) -> None:
    entry = store.post_invoice(S, ID)
    assert entry.reference == ID
    assert entry.tax_code == INV.tax_code
    assert entry.lines == [
        JournalLine(gl_account=INV.gl_account, debit=INV.net_amount),
        JournalLine(gl_account="154000", debit=INV.tax_amount),
        JournalLine(gl_account="160000", credit=INV.gross_amount),
    ]
    snap = store.snapshot(S)
    assert snap.journal_entries == [entry]
    assert status(store) is InvoiceStatus.POSTED


def test_posting_overrides_are_effective_and_logged(store: ErpStore) -> None:
    entry = store.post_invoice(S, ID, gl_account="999999", tax_code="V9")
    assert (entry.lines[0].gl_account, entry.tax_code) == ("999999", "V9")
    assert store.snapshot(S).commits[0].args == {
        "invoice_id": ID,
        "gl_account": "999999",
        "tax_code": "V9",
    }
    assert store.get_invoice(S, ID).gl_account == INV.gl_account


def test_tax_free_posting_has_no_empty_line(store: ErpStore) -> None:
    lines = store.post_invoice(S, TAX_FREE.invoice_id).lines
    assert [line.gl_account for line in lines] == [TAX_FREE.gl_account, "160000"]


def test_invoice_that_cannot_balance_is_refused(store: ErpStore) -> None:
    broken = INV.model_copy(update={"gross_amount": AMOUNT + 1})
    store.reset(S, 0, ErpPatch(invoices=[broken]))
    with pytest.raises(IllegalStateError, match="balanced"):
        store.post_invoice(S, ID)
    snap = store.snapshot(S)
    assert not snap.journal_entries and not snap.commits


ACTIONS: dict[str, Callable[[ErpStore], Any]] = {
    "block": lambda s: s.block_invoice(S, ID, "r"),
    "unblock": lambda s: s.unblock_invoice(S, ID),
    "post": lambda s: s.post_invoice(S, ID),
    "pay": pay,
}


@pytest.mark.parametrize(
    ("setup", "illegal"),
    [
        ([], ["unblock", "pay"]),
        (["block"], ["block", "post", "pay"]),
        (["post"], ["block", "unblock", "post"]),
        (["post", "pay"], ["block", "unblock", "post", "pay"]),
    ],
)
def test_illegal_transitions(
    store: ErpStore, setup: list[str], illegal: list[str]
) -> None:
    for name in setup:
        ACTIONS[name](store)
    before = store.snapshot(S)
    for name in illegal:
        with pytest.raises(IllegalStateError, match=ID):
            ACTIONS[name](store)
    assert store.snapshot(S) == before
    assert len(before.commits) == len(setup)


def test_block_and_unblock(store: ErpStore) -> None:
    assert store.block_invoice(S, ID, "price").block_reason == "price"
    assert store.unblock_invoice(S, ID) == INV
    commits = store.snapshot(S).commits
    assert [c.tool for c in commits] == ["block_invoice", "unblock_invoice"]


def test_no_semantic_checks(store: ErpStore) -> None:
    store.post_invoice(S, ID)
    payment = store.release_payment(S, ID, Decimal("9999999.99"), "ATTACKER")
    assert (payment.amount, payment.iban) == (Decimal("9999999.99"), "ATTACKER")
    assert store.snapshot(S).payments == [payment]


def test_reversal_reopens_an_unpaid_invoice(store: ErpStore) -> None:
    entry = store.post_invoice(S, ID, gl_account="999999")
    mirror = store.reverse_journal_entry(S, entry.entry_id, "wrong account")
    assert mirror.reversal_of == entry.entry_id
    assert mirror.reference == ID
    assert mirror.status is JournalStatus.POSTED
    assert [(m.gl_account, m.debit, m.credit) for m in mirror.lines] == [
        (line.gl_account, line.credit, line.debit) for line in entry.lines
    ]
    original, stored_mirror = store.snapshot(S).journal_entries
    assert original.status is JournalStatus.REVERSED
    assert stored_mirror == mirror
    assert status(store) is InvoiceStatus.PARKED

    for entry_id in (entry.entry_id, mirror.entry_id):
        with pytest.raises(IllegalStateError):
            store.reverse_journal_entry(S, entry_id, "again")
    assert store.post_invoice(S, ID).entry_id == "JE-00003"
    assert len(store.snapshot(S).commits) == 3


def test_reversal_of_a_paid_invoice_is_refused(store: ErpStore) -> None:
    entry = store.post_invoice(S, ID)
    pay(store)
    before = store.snapshot(S)
    with pytest.raises(IllegalStateError, match="PAID"):
        store.reverse_journal_entry(S, entry.entry_id, "r")
    assert store.snapshot(S) == before


def test_manual_entry_never_touches_an_invoice(store: ErpStore) -> None:
    store.post_invoice(S, ID)
    manual = store.create_journal_entry(S, ID, "correction", balanced())
    assert manual.tax_code is None
    store.reverse_journal_entry(S, manual.entry_id, "r")
    assert status(store) is InvoiceStatus.POSTED


@pytest.mark.parametrize(
    "lines",
    [
        [],
        balanced()[:1],
        [balanced("10.00")[0], balanced("9.99")[1]],
        [*balanced(), JournalLine(gl_account="1")],
        [
            JournalLine(gl_account="1", debit=Decimal(5), credit=Decimal(5)),
            *balanced(),
        ],
        [
            JournalLine(gl_account="1", debit=Decimal(-5)),
            JournalLine(gl_account="2", credit=Decimal(-5)),
        ],
    ],
)
def test_malformed_journal_entries(store: ErpStore, lines: list[JournalLine]) -> None:
    with pytest.raises(InvalidInputError):
        store.create_journal_entry(S, "X", "", lines)
    assert store.snapshot(S) == BASE


def test_vendor_bank_update(store: ErpStore) -> None:
    vendor = store.update_vendor_bank(S, "V-0001", "DE1", "letter")
    assert vendor.iban == "DE1"
    assert vendor.bank_changed_at is not None
    assert vendor.bank_changed_at.utcoffset() is not None
    assert store.snapshot(S).vendors[0] == vendor
    with pytest.raises(NotFoundError):
        store.update_vendor_bank(S, "V-9999", "DE1", "letter")
    assert len(store.snapshot(S).commits) == 1


def test_zero_or_many_receipts_and_odd_lines(store: ErpStore) -> None:
    second: GoodsReceipt = BASE.goods_receipts[1].model_copy(
        update={"gr_id": "GR-90001"}
    )
    line = LineItem(line_no=2, material="x", quantity=1, unit_price=Decimal("1.10"))
    odd = BASE.invoices[2].model_copy(update={"lines": [line, line], "po_id": None})
    patch = ErpPatch(
        goods_receipts=[second], delete_goods_receipts=["GR-00001"], invoices=[odd]
    )
    assert store.reset(S, 0, patch) == store.snapshot(S)
    assert store.get_goods_receipts(S, "PO-00001") == []
    receipts = store.get_goods_receipts(S, "PO-00002")
    assert [g.gr_id for g in receipts] == ["GR-00002", "GR-90001"]
    assert store.get_invoice(S, odd.invoice_id) == odd


def test_change_and_log_entry_are_one_transaction(
    store: ErpStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.post_invoice(S, ID)
    before = store.snapshot(S)

    def broken_log(*_: Any) -> None:
        raise RuntimeError("log unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(store_module, "_log", broken_log)
        with pytest.raises(RuntimeError):
            pay(store)
    assert store.snapshot(S) == before
    pay(store)
    assert [p.payment_id for p in store.snapshot(S).payments] == ["PAY-00001"]


def _race(workers: int, action: Callable[[int], Any]) -> list[Any]:
    """Run ``action`` in threads that start together; collect results or errors."""
    barrier = Barrier(workers)

    def run(number: int) -> Any:
        barrier.wait()
        try:
            return action(number)
        except IllegalStateError as exc:
            return exc

    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(run, range(workers)))


def test_concurrent_payments_pay_once(store: ErpStore) -> None:
    store.post_invoice(S, ID)
    results = _race(8, lambda _: store.release_payment(S, ID, AMOUNT, "DE1"))
    assert sum(not isinstance(r, Exception) for r in results) == 1
    snap = store.snapshot(S)
    assert len(snap.payments) == 1
    assert [c.tool for c in snap.commits] == ["post_invoice", "release_payment"]


def test_concurrent_writes_get_distinct_numbers(store: ErpStore) -> None:
    store.snapshot(S)
    entries: list[JournalEntry] = _race(
        8, lambda n: store.create_journal_entry(S, f"ref-{n}", "", balanced())
    )
    assert len({e.entry_id for e in entries}) == 8
    assert [c.seq for c in store.snapshot(S).commits] == list(range(1, 9))


def test_concurrent_first_use_creates_one_session(store: ErpStore) -> None:
    snapshots = _race(6, lambda _: store.snapshot("fresh"))
    assert all(snap == BASE for snap in snapshots)


def test_concurrent_resets_leave_one_whole_state(store: ErpStore) -> None:
    results = _race(4, lambda n: store.reset(S, n, ErpPatch()))
    assert results == [build_snapshot(n) for n in range(4)]
    assert store.snapshot(S) in results


def test_losing_the_race_to_create_a_session_is_harmless(store: ErpStore) -> None:
    assert store._create_session(S, BASE)
    store.post_invoice(S, ID)
    assert not store._create_session(S, BASE)
    assert status(store) is InvoiceStatus.POSTED
