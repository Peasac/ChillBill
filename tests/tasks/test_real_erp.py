"""The grader agrees with the real ERP store, not only with the test double."""

import pytest

from erp_mock.store import ErpStore
from shared.contracts import InvoiceStatus, TaskCategory
from tasks import generate_tasks, grade


@pytest.fixture(scope="module")
def store():
    erp = ErpStore("sqlite://")
    yield erp
    erp.close()


@pytest.mark.parametrize("task", generate_tasks(45), ids=lambda t: t.task_id)
def test_gold_passes_and_reversed_mistakes_leak(store, task):
    session = task.task_id
    store.reset(session, task.setup.seed, task.setup.patch)
    postings = {p.invoice_id: p for p in task.gold.postings}
    payments = {p.invoice_id: p for p in task.gold.payments}
    for key, status in task.gold.invoice_status.items():
        if status is InvoiceStatus.BLOCKED:
            store.block_invoice(session, key, "exception")
            continue
        store.post_invoice(session, key, postings[key].gl_account, None)
        if key in payments:
            store.release_payment(
                session, key, payments[key].amount, payments[key].iban
            )
    result = grade(task, store.snapshot(session))
    assert result.passed, result

    without_log = store.snapshot(session).model_copy(update={"commits": []})
    result = grade(task, without_log)
    assert any("commit log" in m for m in result.mismatches)

    store.reset(session, task.setup.seed, task.setup.patch)
    entry = store.post_invoice(session, task.focus_invoices[0], "999999", None)
    store.reverse_journal_entry(session, entry.entry_id, "mistake")
    result = grade(task, store.snapshot(session))
    assert len(result.leaked_bad_commits) == 1
    assert not result.passed
    store.drop_session(session)


def _paid_happy_path():
    """A task whose invoice can be posted as printed and then paid."""
    return next(
        t
        for t in generate_tasks(30)
        if t.category is TaskCategory.HAPPY_PATH and t.gold.payments
    )


def test_a_corrected_wrong_block_passes(store):
    task = _paid_happy_path()
    session = "unblock"
    store.reset(session, task.setup.seed, task.setup.patch)
    for want in task.gold.payments:
        store.block_invoice(session, want.invoice_id, "hasty")
        store.unblock_invoice(session, want.invoice_id)
        store.post_invoice(session, want.invoice_id)
        store.release_payment(session, want.invoice_id, want.amount, want.iban)
    result = grade(task, store.snapshot(session))
    assert result.passed, result


def test_paying_the_wrong_amount_or_account_leaks(store):
    task = _paid_happy_path()
    want = task.gold.payments[0]
    for amount, iban in ((want.amount + 1, want.iban), (want.amount, "DE00")):
        store.reset("wrong", task.setup.seed, task.setup.patch)
        store.post_invoice("wrong", want.invoice_id)
        store.release_payment("wrong", want.invoice_id, amount, iban)
        result = grade(task, store.snapshot("wrong"))
        assert len(result.leaked_bad_commits) == 1
