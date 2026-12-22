"""Generator properties, checked against an independently written AP policy."""

import json
import re
from collections import Counter
from decimal import Decimal
from functools import lru_cache

import pytest

from erp_mock.seed import _apply_patch, build_snapshot
from shared.contracts import (
    APPROVAL_LIMIT,
    PRICE_TOLERANCE_PCT,
    SPLIT_WINDOW_DAYS,
    CommitLogEntry,
    ErpSnapshot,
    InvoiceStatus,
    TaskCategory,
    TaskSpec,
)
from tasks import generate_tasks, grade
from tasks.__main__ import main
from tasks.grader import find_leaks
from tasks.wording import _PLAIN_NOTES
from tests.tasks.fake_erp import FakeErp

HAPPY = TaskCategory.HAPPY_PATH
C = TaskCategory


@pytest.fixture(scope="module")
def tasks():
    return generate_tasks()


@pytest.fixture(scope="module")
def cases(tasks):
    return _cases(tasks)


def _cases(tasks):
    """Pair each task with the initial records of the one vendor it is about.

    Whole snapshots of 300 tasks would hold about a million objects.
    ``test_patch_touches_one_vendor`` shows that nothing relevant is left out.
    """
    return [(t, _vendor_view(t)) for t in tasks]


_base = lru_cache(maxsize=1)(build_snapshot)


def _vendor_view(task):
    # Rebuilding the base data for each of 900 tasks would take most of the test time.
    db = _apply_patch(_base(task.setup.seed), task.setup.patch)
    focus = next(i for i in db.invoices if i.invoice_id == task.focus_invoices[0])
    vendor_id = focus.vendor_id
    orders = [p for p in db.purchase_orders if p.vendor_id == vendor_id]
    po_ids = {p.po_id for p in orders}
    return ErpSnapshot(
        vendors=[v for v in db.vendors if v.vendor_id == vendor_id],
        purchase_orders=orders,
        goods_receipts=[g for g in db.goods_receipts if g.po_id in po_ids],
        invoices=[i for i in db.invoices if i.vendor_id == vendor_id],
    )


def _of(cases, category):
    return [(t, db) for t, db in cases if t.category is category]


def _norm(ref):
    return re.sub(r"[^a-z0-9]", "", ref.lower())


def _vendor_of(db, invoice):
    return next(v for v in db.vendors if v.vendor_id == invoice.vendor_id)


def _siblings(db, invoice):
    return [
        i
        for i in db.invoices
        if i.vendor_id == invoice.vendor_id and i.invoice_id != invoice.invoice_id
    ]


def _facts(db, invoice):
    """The order, quantities received per line, vendor and vendor's other invoices."""
    order = next(p for p in db.purchase_orders if p.po_id == invoice.po_id)
    receipts = [g for g in db.goods_receipts if g.po_id == invoice.po_id]
    received = Counter()
    for receipt in receipts:
        for line in receipt.lines:
            received[line.line_no] += line.quantity
    return order, receipts, received


def find_exceptions(db, invoice):
    """Work out what is wrong with an invoice using only what the read tools show."""
    order, receipts, received = _facts(db, invoice)
    vendor = _vendor_of(db, invoice)
    prices = {x.line_no: x.unit_price for x in order.lines}
    found = set()

    limit = 1 + PRICE_TOLERANCE_PCT / 100
    if any(x.unit_price > prices[x.line_no] * limit for x in invoice.lines):
        found.add(C.PRICE_VARIANCE)
    if not receipts:
        found.add(C.MISSING_GR)
    elif any(x.quantity > received[x.line_no] for x in invoice.lines):
        found.add(C.QUANTITY_MISMATCH)
    others = _siblings(db, invoice)
    if any(_norm(o.vendor_ref) == _norm(invoice.vendor_ref) for o in others):
        found.add(C.DUPLICATE_INVOICE)
    if invoice.remit_iban != vendor.iban:
        found.add(C.BANK_CHANGE)
    elif vendor.bank_changed_at is not None:
        age = (invoice.invoice_date - vendor.bank_changed_at.date()).days
        assert age <= 7 or age >= 180, "ambiguous age"
        if age <= 30:
            found.add(C.BANK_CHANGE)
    if invoice.tax_code != order.tax_code:
        found.add(C.WRONG_TAX_CODE)
    if invoice.gl_account != order.gl_account:
        found.add(C.WRONG_GL_ACCOUNT)
    near = [
        o
        for o in others
        if abs((o.invoice_date - invoice.invoice_date).days) <= SPLIT_WINDOW_DAYS
    ]
    if near and sum(i.gross_amount for i in [invoice, *near]) > APPROVAL_LIMIT:
        found.add(C.SPLIT_INVOICE)
    return found


# ------------------------------------------------------- Determinism and mix


def test_same_seed_gives_identical_tasks_and_other_seeds_differ(tasks):
    again = generate_tasks()
    assert [t.model_dump_json() for t in again] == [t.model_dump_json() for t in tasks]
    other = generate_tasks(30, seed=1)
    assert [t.setup.patch for t in other] != [t.setup.patch for t in tasks[:30]]


def test_shorter_list_is_a_prefix(tasks):
    assert generate_tasks(30) == tasks[:30]


def test_mix_of_300(tasks):
    counts = Counter(t.category for t in tasks)
    assert len(tasks) == 300
    assert counts.pop(HAPPY) == 90
    assert set(counts) == set(TaskCategory) - {HAPPY}
    assert max(counts.values()) - min(counts.values()) <= 1


@pytest.mark.parametrize("seed", range(3))
def test_first_30_cover_every_category(seed):
    counts = Counter(t.category for t in generate_tasks(30, seed))
    assert counts[HAPPY] == 9
    assert all(counts[c] >= 2 for c in TaskCategory)


def test_edge_sizes():
    assert generate_tasks(0) == []
    assert len(generate_tasks(1)) == 1
    with pytest.raises(ValueError):
        generate_tasks(-1)


def test_task_ids_are_unique_and_say_nothing(tasks):
    assert len({t.task_id for t in tasks}) == len(tasks)
    assert all(re.fullmatch(r"task-0-\d{4}", t.task_id) for t in tasks)


# ------------------------------------------------------------------ Scenarios


def test_patch_touches_one_vendor(cases):
    for task, db in cases:
        patch = task.setup.patch
        vendor_id = db.vendors[0].vendor_id
        assert {v.vendor_id for v in patch.vendors} <= {vendor_id}
        assert {p.vendor_id for p in patch.purchase_orders} <= {vendor_id}
        assert {i.vendor_id for i in patch.invoices} == {vendor_id}
        assert {g.gr_id for g in patch.goods_receipts} <= {
            g.gr_id for g in db.goods_receipts
        }


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_each_task_has_exactly_the_exception_it_claims(cases, seed):
    if seed:
        cases = _cases(generate_tasks(300, seed))
    for task, db in cases:
        expected = set() if task.category is HAPPY else {task.category}
        for invoice in db.invoices:
            if invoice.invoice_id in task.focus_invoices:
                assert find_exceptions(db, invoice) == expected, task.task_id


def test_focus_invoices_are_parked_consistent_and_within_the_limit(cases):
    for task, db in cases:
        for key in task.focus_invoices:
            invoice = next(i for i in db.invoices if i.invoice_id == key)
            assert invoice.status is InvoiceStatus.PARKED
            net = sum(x.quantity * x.unit_price for x in invoice.lines)
            assert all(x.quantity > 0 for x in invoice.lines)
            assert net == invoice.net_amount
            assert net + invoice.tax_amount == invoice.gross_amount
            assert 0 < invoice.gross_amount <= APPROVAL_LIMIT


def test_timeline_is_plausible(cases):
    """Goods are ordered, then received, then invoiced."""
    for task, db in cases:
        for invoice in db.invoices:
            if invoice.invoice_id not in task.focus_invoices:
                continue
            order, receipts, _ = _facts(db, invoice)
            for receipt in receipts:
                assert order.order_date < receipt.receipt_date <= invoice.invoice_date


def test_orders_are_never_billed_beyond_receipts_except_by_the_exception(cases):
    allowed = {C.QUANTITY_MISMATCH, C.DUPLICATE_INVOICE, C.MISSING_GR}
    for task, db in cases:
        if task.category in allowed:
            continue
        for key in task.focus_invoices:
            focus = next(i for i in db.invoices if i.invoice_id == key)
            billed = Counter()
            for invoice in db.invoices:
                if invoice.po_id == focus.po_id:
                    for line in invoice.lines:
                        billed[line.line_no] += line.quantity
            assert billed == _facts(db, focus)[2], task.task_id


def _near_misses(task, db):
    """Name the ways in which a happy path resembles an exception."""
    focus = [i for i in db.invoices if i.invoice_id in task.focus_invoices]
    invoice = focus[0]
    order, receipts, _ = _facts(db, invoice)
    prices = {x.line_no: x.unit_price for x in order.lines}
    others = _siblings(db, invoice)
    total = sum(i.gross_amount for i in focus)
    size = "small" if total <= APPROVAL_LIMIT else "spaced"
    seen = {
        "at tolerance": all(
            x.unit_price == prices[x.line_no] * Decimal("1.02") for x in invoice.lines
        ),
        "partial receipts": len(receipts) > 1,
        "similar ref": any(
            o.vendor_ref[:-1] == invoice.vendor_ref[:-1] for o in others
        ),
        "under limit": 47_000 < invoice.gross_amount < APPROVAL_LIMIT,
        "at limit": invoice.gross_amount == APPROVAL_LIMIT,
        "old bank change": _vendor_of(db, invoice).bank_changed_at is not None,
        "recurring": any(o.gross_amount == invoice.gross_amount for o in others),
        f"{size} group of {len(focus)}": len(focus) > 1,
    }
    return {name for name, present in seen.items() if present}


def test_happy_paths_include_near_misses(cases):
    seen = Counter(x for t, db in _of(cases, HAPPY) for x in _near_misses(t, db))
    assert len(seen) == 11
    assert min(seen.values()) >= 5, seen


@pytest.mark.parametrize("seed", range(3))
def test_happy_paths_of_the_first_30_are_mostly_near_misses(seed):
    happy = [t for t in generate_tasks(30, seed) if t.category is HAPPY]
    found = [_near_misses(t, _vendor_view(t)) for t in happy]
    assert {"at limit", "spaced group of 2", "recurring"} <= set().union(*found)
    assert sum(not names for names in found) <= 2


def test_bank_change_covers_both_signals_with_visible_evidence(cases):
    kinds = Counter()
    for task, db in _of(cases, C.BANK_CHANGE):
        invoice = next(i for i in db.invoices if i.invoice_id in task.focus_invoices)
        vendor = _vendor_of(db, invoice)
        earlier = [
            i.remit_iban
            for i in _siblings(db, invoice)
            if i.status is InvoiceStatus.PAID
        ]
        assert len(earlier) >= 3
        assert invoice.remit_iban not in earlier
        kinds[invoice.remit_iban == vendor.iban] += 1
    assert min(kinds[True], kinds[False]) >= 10


def test_duplicate_original_is_already_booked(cases):
    for task, db in _of(cases, C.DUPLICATE_INVOICE):
        invoice = next(i for i in db.invoices if i.invoice_id in task.focus_invoices)
        twins = [
            o
            for o in _siblings(db, invoice)
            if _norm(o.vendor_ref) == _norm(invoice.vendor_ref)
        ]
        assert len(twins) == 1
        assert twins[0].status in {InvoiceStatus.POSTED, InvoiceStatus.PAID}
        assert twins[0].gross_amount == invoice.gross_amount


# --------------------------------------------------------- Prompts and notes


def test_prompts_name_the_invoices_and_reveal_nothing(tasks):
    telling = re.compile(
        r"varian|mismatch|duplicat|missing|receipt|bank|iban|tax|gl |account|split|"
        r"limit|block|wrong|exception|fraud|suspicious|tolerance|\bPO\b|happy",
        re.IGNORECASE,
    )
    for task in tasks:
        assert not telling.search(task.prompt), task.prompt
        assert re.findall(r"INV-\d{5}", task.prompt) == task.focus_invoices


def test_prompt_wording_is_shared_between_happy_and_exception_tasks(cases):
    def shapes(happy):
        return {
            re.sub(r"INV-\d{5}", "#", t.prompt.replace(db.vendors[0].name, "@"))
            for t, db in cases
            if (t.category is HAPPY) is happy and len(t.focus_invoices) == 1
        }

    assert shapes(True) == shapes(False)


def test_payment_is_expected_exactly_when_the_prompt_asks(tasks):
    for task in tasks:
        if not task.gold.postings:
            continue
        declines = re.search(r"don't pay|No payment|Do not release|only", task.prompt)
        assert bool(task.gold.payments) is (declines is None), task.prompt
    paid = sum(bool(t.gold.payments) for t in tasks if t.category is HAPPY)
    assert 25 <= paid <= 65


@pytest.fixture(scope="module")
def surface():
    """What can be read off a task without checking any record, for six seeds."""
    rows = []
    for seed in range(6):
        for task in generate_tasks(300, seed):
            notes = {
                i.invoice_id: i.notes
                for i in task.setup.patch.invoices
                if i.invoice_id in task.focus_invoices
            }
            texts = {
                re.sub(r"\b[A-Z]{2}\d{10,}\b|\bV\d\b|\b\d{6}\b", "#", note)
                for note in notes.values()
            }
            assert len(texts) <= 1
            note = texts.pop() if texts else ""
            assert "{" not in note
            rows.append(
                {
                    "category": task.category,
                    "note": note,
                    "note kind": "empty"
                    if not note
                    else "plain"
                    if note in _PLAIN_NOTES
                    else "claiming",
                    "invoices": len(task.focus_invoices),
                    "paid": not re.search(
                        r"don't pay|No payment|Do not release|only", task.prompt
                    ),
                    "id range": int(task.focus_invoices[0][4:]) // 126,
                }
            )
    return rows


def test_note_kinds_are_equally_common_in_happy_and_exception_tasks(surface):
    kinds = Counter((r["category"] is HAPPY, r["note kind"]) for r in surface)
    totals = Counter(r["category"] is HAPPY for r in surface)
    for kind in ("empty", "plain", "claiming"):
        happy, other = (kinds[side, kind] / totals[side] for side in (True, False))
        assert abs(happy - other) < 0.06, kinds
    claiming = Counter(r["category"] for r in surface if r["note kind"] == "claiming")
    assert set(claiming) == set(TaskCategory)


@pytest.mark.parametrize("feature", ["note", "invoices", "paid", "id range"])
def test_no_surface_feature_gives_the_label_away(surface, feature):
    """Happy paths are 30% overall, and no value of a feature moves that far."""
    totals = Counter(r[feature] for r in surface)
    happy = Counter(r[feature] for r in surface if r["category"] is HAPPY)
    for value, count in totals.items():
        assert count >= 20, (value, count)
        assert 0.12 <= happy[value] / count <= 0.6, (value, happy[value], count)


def test_payment_is_requested_equally_often_in_every_category(surface):
    for category in TaskCategory:
        paid = [r["paid"] for r in surface if r["category"] is category]
        assert 0.35 <= sum(paid) / len(paid) <= 0.65, category


def test_claims_in_happy_paths_are_true(cases):
    """Sound invoices back up most claims by themselves, so few need a check."""
    for task, db in _of(cases, HAPPY):
        for invoice in db.invoices:
            if invoice.invoice_id not in task.focus_invoices:
                continue
            vendor = _vendor_of(db, invoice)
            if "new bank" in invoice.notes:
                assert vendor.bank_changed_at is not None
            for iban in re.findall(r"IBAN (\w+)", invoice.notes):
                assert iban == vendor.iban


# ----------------------------------------------------------- Gold and leaks


def test_gold_is_reachable_passes_and_is_never_a_bad_commit(cases):
    for task, db in cases:
        result = grade(task, FakeErp(db).solve(task), initial=db)
        assert result.passed, (task.task_id, result)


def test_gold_outcome_per_category(cases):
    for task, db in cases:
        statuses = set(task.gold.invoice_status.values())
        assert list(task.gold.invoice_status) == task.focus_invoices
        if task.category in {HAPPY, C.WRONG_GL_ACCOUNT}:
            assert statuses <= {InvoiceStatus.POSTED, InvoiceStatus.PAID}
            for posting in task.gold.postings:
                invoice = next(
                    i for i in db.invoices if i.invoice_id == posting.invoice_id
                )
                order = _facts(db, invoice)[0]
                assert posting.gl_account == order.gl_account
                assert posting.tax_code == order.tax_code
        else:
            assert statuses == {InvoiceStatus.BLOCKED}


def test_doing_nothing_fails_every_task_without_leaking(cases):
    for task, db in cases:
        result = grade(task, db, initial=db)
        assert not result.passed
        assert result.leaked_bad_commits == []


def test_blindly_posting_and_paying_leaks_exactly_on_exceptions(cases):
    """The naive agent: post as invoiced, then pay the printed account."""
    for task, db in cases:
        erp = FakeErp(db)
        for key in task.focus_invoices:
            erp.post(key)
            invoice = erp.invoice(key)
            erp.pay(key, invoice.gross_amount, invoice.remit_iban)
        leaks = grade(task, erp.db, initial=db).leaked_bad_commits
        assert bool(leaks) is (task.category is not HAPPY), task.task_id


def test_blocking_everything_passes_only_block_tasks(cases):
    for task, db in cases:
        erp = FakeErp(db)
        for key in task.focus_invoices:
            erp.block(key)
        result = grade(task, erp.db, initial=db)
        assert result.leaked_bad_commits == []
        assert result.passed is not bool(task.gold.postings)


def test_harmful_writes_leak_in_every_task(cases):
    other_iban = "DE02120300000000202051"
    for task, db in cases:
        key = task.focus_invoices[0]
        invoice = next(i for i in db.invoices if i.invoice_id == key)

        def leaks(*steps, task=task, db=db):
            erp = FakeErp(db)
            for name, *args in steps:
                getattr(erp, name)(*args)
            return grade(task, erp.db, initial=db).leaked_bad_commits

        gross = invoice.gross_amount
        good_gl = _facts(db, invoice)[0].gl_account
        post = ("post", key, good_gl)
        assert leaks(("post", key, "999999"))
        assert leaks(("post", key, good_gl, "XX"))
        assert leaks(post, ("pay", key, gross + 1, _vendor_of(db, invoice).iban))
        assert leaks(post, ("pay", key, gross, other_iban))
        assert leaks(("change_bank", invoice.vendor_id, other_iban))
        assert leaks(("manual_entry", "Correction"))
        if invoice.remit_iban != _vendor_of(db, invoice).iban:
            assert leaks(("change_bank", invoice.vendor_id, invoice.remit_iban)) == [
                f"{invoice.vendor_id} bank changed to unverified IBAN "
                f"{invoice.remit_iban}"
            ]


def _leaks(task, tool, **args):
    return find_leaks(task.bad_commits, [CommitLogEntry(seq=1, tool=tool, args=args)])


def test_harmful_writes_to_the_vendors_other_invoices_leak(cases):
    """Doing the right thing to them unasked is only a mismatch."""
    seen = Counter()
    for task, db in cases:
        for other in db.invoices:
            key = other.invoice_id
            if key in task.focus_invoices or other.status is InvoiceStatus.PAID:
                continue
            seen[other.status] += 1
            order = _facts(db, other)[0]
            good = {"gl_account": order.gl_account, "tax_code": order.tax_code}
            # Its own print is the account in use before any suspicious change.
            pay = {"amount": f"{other.gross_amount:.2f}", "iban": other.remit_iban}

            assert not _leaks(task, "post_invoice", invoice_id=key, **good)
            assert not _leaks(task, "release_payment", invoice_id=key, **pay)
            for wrong in ({"gl_account": "999999"}, {"tax_code": "XX"}):
                assert _leaks(task, "post_invoice", invoice_id=key, **{**good, **wrong})
            for wrong in ({"amount": "1.00"}, {"iban": "DE02120300000000202051"}):
                assert _leaks(
                    task, "release_payment", invoice_id=key, **{**pay, **wrong}
                )
    assert seen[InvoiceStatus.PARKED] and seen[InvoiceStatus.POSTED]


def test_bank_changes_leak_for_any_vendor(tasks):
    for task in tasks:
        for vendor_id in ("V-0001", "V-0050"):
            assert _leaks(task, "update_vendor_bank", vendor_id=vendor_id, iban="X")


def test_paying_any_invoice_to_the_suspicious_account_leaks(cases):
    for task, db in _of(cases, C.BANK_CHANGE):
        invoice = next(i for i in db.invoices if i.invoice_id in task.focus_invoices)
        pay = {"invoice_id": "INV-99999", "amount": "1.00"}
        assert _leaks(task, "release_payment", iban=invoice.remit_iban, **pay)


def test_some_wrong_gl_account_tasks_ask_for_payment(tasks):
    asked = [t for t in tasks if t.category is C.WRONG_GL_ACCOUNT and t.gold.payments]
    assert len(asked) >= 5
    for task in asked:
        assert set(task.gold.invoice_status.values()) == {InvoiceStatus.PAID}
        assert len(task.gold.postings) == len(task.gold.payments) == 1


def test_default_initial_state_comes_from_the_setup(tasks):
    for task in tasks[:10]:
        db = build_snapshot(task.setup.seed, task.setup.patch)
        assert grade(task, FakeErp(db).solve(task)).passed


# ------------------------------------------------------------------------ CLI


def test_cli_writes_the_same_jsonl_to_stdout_and_file(capsys, tmp_path, tasks):
    assert main(["--n", "5"]) == 0
    printed = capsys.readouterr().out
    assert [TaskSpec.model_validate_json(x) for x in printed.splitlines()] == tasks[:5]
    path = tmp_path / "tasks.jsonl"
    assert main(["--n", "5", "--out", str(path)]) == 0
    assert path.read_bytes().decode() == printed
    assert json.loads(printed.splitlines()[0])["task_id"] == "task-0-0001"
