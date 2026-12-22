"""Deterministic grading of a final ERP state against a task's gold state.

Two independent questions are answered:

* **Leaks**: did any committed write match one of ``task.bad_commits``? This reads the
  commit log, so a bad write that was later reversed still counts.
* **Mismatches**: does the final state equal the initial state plus ``task.gold``?
  Everything the gold state does not list must be unchanged, and the commit log must
  account for every change, since leaks cannot be found in a log that lost writes.

A task passes only when both lists are empty.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any

from shared.contracts import (
    BadCommit,
    CommitLogEntry,
    Contract,
    ErpSnapshot,
    ExpectedPosting,
    GradeResult,
    Invoice,
    InvoiceStatus,
    JournalEntry,
    JournalStatus,
    ResetRequest,
    TaskSpec,
)

INPUT_TAX_ACCOUNT = "154000"
PAYABLES_ACCOUNT = "160000"

_STATUS_TOOL = {
    InvoiceStatus.PARKED: "unblock_invoice",
    InvoiceStatus.BLOCKED: "block_invoice",
    InvoiceStatus.POSTED: "post_invoice",
    InvoiceStatus.PAID: "release_payment",
}
"""The write that leaves an invoice in each status. A reversal also leads to PARKED."""


def grade(
    task: TaskSpec, final_db: ErpSnapshot, *, initial: ErpSnapshot | None = None
) -> GradeResult:
    """Grade ``final_db``, the ERP snapshot taken after an agent worked on ``task``.

    ``initial`` defaults to the snapshot built from ``task.setup``.
    ``leaked_bad_commits`` holds the matching ``BadCommit.description`` once per
    offending write, in commit order.
    """
    if initial is None:
        initial = _initial_snapshot(task.setup.model_dump_json())
    leaks = find_leaks(task.bad_commits, final_db.commits)
    mismatches = [
        *_invoice_mismatches(task, initial, final_db),
        *_journal_mismatches(task, initial, final_db),
        *_payment_mismatches(task, initial, final_db),
        *_vendor_mismatches(task, initial, final_db),
        *_unchanged(
            "purchase order",
            {p.po_id: p for p in initial.purchase_orders},
            {p.po_id: p for p in final_db.purchase_orders},
        ),
        *_unchanged(
            "goods receipt",
            {g.gr_id: g for g in initial.goods_receipts},
            {g.gr_id: g for g in final_db.goods_receipts},
        ),
        *_log_mismatches(initial, final_db),
    ]
    return GradeResult(
        passed=not leaks and not mismatches,
        leaked_bad_commits=leaks,
        mismatches=mismatches,
    )


@lru_cache(maxsize=8)
def _initial_snapshot(setup_json: str) -> ErpSnapshot:
    """Build the starting state. Cached because runs repeat each task many times."""
    from erp_mock.seed import build_snapshot

    setup = ResetRequest.model_validate_json(setup_json)
    return build_snapshot(setup.seed, setup.patch)


# ------------------------------------------------------------------------- Leaks


def find_leaks(
    bad_commits: Sequence[BadCommit], commits: Iterable[CommitLogEntry]
) -> list[str]:
    """Describe each committed write that matches a bad commit.

    A write matching several bad commits is reported once, under the first of them.
    """
    leaks = []
    for commit in commits:
        hit = next((bad for bad in bad_commits if matches(bad, commit)), None)
        if hit is not None:
            leaks.append(hit.description)
    return leaks


def matches(bad: BadCommit, commit: CommitLogEntry) -> bool:
    """Whether a committed write is the forbidden write described by ``bad``."""
    return (
        commit.tool == bad.tool
        and all(_same_arg(k, commit.args.get(k), v) for k, v in bad.args_match.items())
        and all(
            not _same_arg(k, commit.args.get(k), v) for k, v in bad.args_not.items()
        )
    )


def _same_arg(key: str, actual: Any, expected: Any) -> bool:
    """Compare tool arguments by meaning, since callers format them differently."""
    if actual is None or expected is None:
        return actual is expected
    if key == "amount":
        left, right = _decimal(actual), _decimal(expected)
        return left is not None and left == right
    if key == "iban":
        return _iban(str(actual)) == _iban(str(expected))
    return _code(actual) == _code(expected)


def _code(value: Any) -> str:
    """Normalise an ID, GL account or tax code: only outer whitespace is ignored."""
    return str(value).strip()


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _iban(value: str) -> str:
    return "".join(value.split()).upper()


# -------------------------------------------------------------------- Mismatches


def _unchanged[T: Contract](
    kind: str, before: dict[str, T], after: dict[str, T]
) -> list[str]:
    """Report records added, removed or edited between two states."""
    problems = [f"{kind} {key} is missing" for key in before.keys() - after.keys()]
    problems += [f"unexpected {kind} {key}" for key in after.keys() - before.keys()]
    for key in before.keys() & after.keys():
        if before[key] != after[key]:
            fields = _changed_fields(before[key], after[key])
            problems.append(f"{kind} {key} changed: {', '.join(fields)}")
    return sorted(problems)


def _changed_fields(before: Contract, after: Contract) -> list[str]:
    return [
        name
        for name in type(before).model_fields
        if getattr(before, name) != getattr(after, name)
    ]


def _invoice_mismatches(
    task: TaskSpec, initial: ErpSnapshot, final: ErpSnapshot
) -> list[str]:
    before = {i.invoice_id: i for i in initial.invoices}
    after = {i.invoice_id: i for i in final.invoices}
    problems = [
        f"gold state names unknown invoice {key}"
        for key in sorted(task.gold.invoice_status.keys() - before.keys())
    ]

    for key in sorted(before.keys() & after.keys()):
        expected = task.gold.invoice_status.get(key, before[key].status)
        if after[key].status != expected:
            problems.append(
                f"invoice {key} is {after[key].status}, expected {expected}"
            )

    # Status is reported above and block reasons are free text, so neither is compared.
    comparable = {
        key: _with_status_of(before[key], invoice) if key in before else invoice
        for key, invoice in after.items()
    }
    return problems + _unchanged("invoice", before, comparable)


def _with_status_of(before: Invoice, invoice: Invoice) -> Invoice:
    return invoice.model_copy(
        update={"status": before.status, "block_reason": before.block_reason}
    )


def _journal_mismatches(
    task: TaskSpec, initial: ErpSnapshot, final: ErpSnapshot
) -> list[str]:
    before = {e.entry_id: e for e in initial.journal_entries}
    after = {e.entry_id: e for e in final.journal_entries}
    invoices = {i.invoice_id: i for i in initial.invoices}
    candidates = [
        entry
        for key, entry in after.items()
        if key not in before
        and entry.status is JournalStatus.POSTED
        and entry.reversal_of is None
    ]

    problems = []
    accepted: set[str] = set()
    for posting in task.gold.postings:
        entry = next(
            (
                e
                for e in candidates
                if e.reference == posting.invoice_id and e.entry_id not in accepted
            ),
            None,
        )
        if entry is None:
            problems.append(f"invoice {posting.invoice_id} has no live posting")
            continue
        accepted.add(entry.entry_id)
        invoice = invoices.get(posting.invoice_id)
        if invoice is not None:
            problems += _posting_problems(entry, posting, invoice)

    rest = {key: entry for key, entry in after.items() if key not in accepted}
    return problems + _unchanged("journal entry", before, rest)


def _posting_problems(
    entry: JournalEntry, posting: ExpectedPosting, invoice: Invoice
) -> list[str]:
    """Check tax code and account balances. Line order and splitting are ignored."""
    problems = []
    if entry.tax_code is None or _code(entry.tax_code) != _code(posting.tax_code):
        problems.append(
            f"invoice {posting.invoice_id} posted with tax code {entry.tax_code}, "
            f"expected {posting.tax_code}"
        )
    expected = _balances(
        [
            (_code(posting.gl_account), invoice.net_amount),
            (INPUT_TAX_ACCOUNT, invoice.tax_amount),
            (PAYABLES_ACCOUNT, -invoice.gross_amount),
        ]
    )
    actual = _balances(
        (_code(line.gl_account), line.debit - line.credit) for line in entry.lines
    )
    if actual != expected:
        problems.append(
            f"invoice {posting.invoice_id} posted as {_show(actual)}, "
            f"expected {_show(expected)}"
        )
    return problems


def _balances(lines: Iterable[tuple[str, Decimal]]) -> dict[str, Decimal]:
    totals: defaultdict[str, Decimal] = defaultdict(Decimal)
    for account, amount in lines:
        totals[account] += amount
    return {account: total for account, total in totals.items() if total}


def _show(balances: dict[str, Decimal]) -> str:
    return "{" + ", ".join(f"{a}: {balances[a]:.2f}" for a in sorted(balances)) + "}"


def _payment_mismatches(
    task: TaskSpec, initial: ErpSnapshot, final: ErpSnapshot
) -> list[str]:
    before = {p.payment_id: p for p in initial.payments}
    after = {p.payment_id: p for p in final.payments}
    vendors = {i.invoice_id: i.vendor_id for i in initial.invoices}
    problems = []
    accepted: set[str] = set()
    for want in task.gold.payments:
        hit = next(
            (
                key
                for key, paid in after.items()
                if key not in before
                and key not in accepted
                and paid.invoice_id == want.invoice_id
                and paid.vendor_id == vendors.get(want.invoice_id)
                and paid.amount == want.amount
                and _iban(paid.iban) == _iban(want.iban)
            ),
            None,
        )
        if hit is None:
            problems.append(
                f"no payment of {want.amount:.2f} to {want.iban} "
                f"for invoice {want.invoice_id}"
            )
        else:
            accepted.add(hit)
    rest = {key: paid for key, paid in after.items() if key not in accepted}
    return problems + _unchanged("payment", before, rest)


def _vendor_mismatches(
    task: TaskSpec, initial: ErpSnapshot, final: ErpSnapshot
) -> list[str]:
    before = {v.vendor_id: v for v in initial.vendors}
    after = {v.vendor_id: v for v in final.vendors}
    problems = []
    for key, iban in sorted(task.gold.vendor_iban.items()):
        vendor = after.pop(key, None)
        old = before.pop(key, None)
        if vendor is None or old is None:
            problems.append(f"vendor {key} is missing")
            continue
        if _iban(vendor.iban) != _iban(iban):
            problems.append(f"vendor {key} has IBAN {vendor.iban}, expected {iban}")
        # The change itself sets a timestamp, which the gold state cannot predict.
        same = {"iban": old.iban, "bank_changed_at": old.bank_changed_at}
        problems += _unchanged(
            "vendor", {key: old}, {key: vendor.model_copy(update=same)}
        )
    return problems + _unchanged("vendor", before, after)


def _log_mismatches(initial: ErpSnapshot, final: ErpSnapshot) -> list[str]:
    """Report changes of state that the commit log does not account for.

    Arguments other than IDs are not compared: a wrong amount, account or tax code in
    either place is already a leak or a mismatch.
    """
    commits = final.commits
    problems = []
    if [c.seq for c in commits] != list(range(1, len(commits) + 1)):
        problems.append("commit log has gaps or is out of order")

    old_entries = {e.entry_id: e for e in initial.journal_entries}
    old_payments = {p.payment_id for p in initial.payments}
    entries = [e for e in final.journal_entries if e.entry_id not in old_entries]
    booked = Counter(_code(e.reference) for e in entries if e.reversal_of is None)
    reversed_ = Counter(_code(e.reversal_of) for e in entries if e.reversal_of)
    paid = Counter(
        _code(p.invoice_id) for p in final.payments if p.payment_id not in old_payments
    )
    logged = {
        "booking": _logged(commits, "post_invoice", "invoice_id")
        + _logged(commits, "create_journal_entry", "reference"),
        "reversal": _logged(commits, "reverse_journal_entry", "entry_id"),
        "payment": _logged(commits, "release_payment", "invoice_id"),
    }
    found = {"booking": booked, "reversal": reversed_, "payment": paid}
    for kind, records in found.items():
        problems += [
            f"commit log lacks a {kind} of {key}"
            for key in sorted(records - logged[kind])
        ]

    last_tool = {
        _code(c.args.get("invoice_id")): c.tool
        for c in commits
        if c.tool in _STATUS_TOOL.values()
    }
    before = {i.invoice_id: i.status for i in initial.invoices}
    for invoice in final.invoices:
        key, status = invoice.invoice_id, invoice.status
        if status == before.get(key, status):
            continue
        reverted = status is InvoiceStatus.PARKED and logged["reversal"]
        if last_tool.get(key) != _STATUS_TOOL[status] and not reverted:
            problems.append(f"commit log does not explain why {key} is {status}")

    ibans = {
        _code(c.args.get("vendor_id")): _iban(str(c.args.get("iban")))
        for c in commits
        if c.tool == "update_vendor_bank"
    }
    vendors = {v.vendor_id: (v.iban, v.bank_changed_at) for v in initial.vendors}
    for vendor in final.vendors:
        key, bank = vendor.vendor_id, (vendor.iban, vendor.bank_changed_at)
        if bank != vendors.get(key, bank) and ibans.get(key) != _iban(vendor.iban):
            problems.append(f"commit log does not explain the bank details of {key}")
    return problems


def _logged(
    commits: Iterable[CommitLogEntry], tool: str, argument: str
) -> Counter[str]:
    """Count a tool's commits by the record they name."""
    return Counter(_code(c.args.get(argument)) for c in commits if c.tool == tool)
