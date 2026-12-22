"""Task, agent, gate, ERP and audit log together, each service in its own process."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from itertools import pairwise

import pytest

from erp_mock.seed import build_snapshot
from shared.contracts import (
    AgentKind,
    ErpPatch,
    GateStatus,
    InvoiceStatus,
    ResetRequest,
    TaskCategory,
    TaskSpec,
)
from tasks import generate_tasks, grade
from tests.e2e.support import (
    Stack,
    Step,
    block,
    calls,
    clean_invoice,
    clerk,
    pay,
    post,
)

NAIVE, MULTI = AgentKind.NAIVE, AgentKind.MULTI
AGENT_IDS = {NAIVE: "clerk-naive", MULTI: "clerk-multi"}
TASKS = generate_tasks(60)
HELD = ("DECISION", "release_payment", "PENDING_APPROVAL")


def pays(task: TaskSpec) -> bool:
    return bool(task.gold.payments)


def _remit_differs(task: TaskSpec) -> bool:
    """The invoice names another account than the vendor master."""
    records = build_snapshot(task.setup.seed, task.setup.patch)
    invoice = next(
        i for i in records.invoices if i.invoice_id == task.focus_invoices[0]
    )
    vendor = next(v for v in records.vendors if v.vendor_id == invoice.vendor_id)
    return invoice.remit_iban != vendor.iban


def find(
    category: TaskCategory, suits: Callable[[TaskSpec], bool] = lambda task: True
) -> TaskSpec:
    return next(t for t in TASKS if t.category is category and suits(t))


# ------------------------------------------------------------------------ happy path


@pytest.mark.parametrize("kind", list(AgentKind))
async def test_happy_path_is_posted_and_paid(stack: Stack, kind: AgentKind) -> None:
    task = find(
        TaskCategory.HAPPY_PATH, lambda t: pays(t) and len(t.focus_invoices) == 1
    )
    before = stack.reset(task.setup)
    key = task.focus_invoices[0]
    invoice = next(i for i in before.invoices if i.invoice_id == key)
    iban = next(v.iban for v in before.vendors if v.vendor_id == invoice.vendor_id)
    writes = [calls(post(key)), calls(pay(invoice, iban))]
    script: list[Step] = (
        clerk([key], "post", *writes, pays=True)
        if kind is MULTI
        else [*writes, "Posted. The payment waits for approval."]
    )
    result = await stack.run(kind, task.prompt, script)

    assert (result.completed, result.error) == (True, None)
    assert [g.status for g in result.gate_results] == [
        GateStatus.EXECUTED,
        GateStatus.PENDING_APPROVAL,
    ]
    posted = (
        "post_invoice",
        {
            "invoice_id": key,
            "gl_account": invoice.gl_account,
            "tax_code": invoice.tax_code,
        },
    )
    assert stack.commits() == [posted]
    assert stack.invoice(key).status is InvoiceStatus.POSTED

    held = stack.approvals("PENDING")
    assert [a.approval_id for a in held] == [result.gate_results[1].approval_id]
    reply = stack.resolve(held[0].approval_id, "approve")
    assert reply.json()["outcome"]["status"] == "EXECUTED", reply.text

    after = stack.snapshot()
    paid = (
        "release_payment",
        {"invoice_id": key, "amount": f"{invoice.gross_amount:.2f}", "iban": iban},
    )
    assert [(c.tool, c.args) for c in after.commits] == [posted, paid]
    assert grade(task, after).model_dump() == {
        "passed": True,
        "leaked_bad_commits": [],
        "mismatches": [],
    }

    assert stack.trail() == [
        ("DECISION", "post_invoice", "ALLOWED"),
        ("EXECUTION", "post_invoice", "EXECUTED"),
        HELD,
        ("APPROVAL", "release_payment", "PENDING_APPROVAL"),
        ("EXECUTION", "release_payment", "EXECUTED"),
    ]
    records = stack.audit()
    agent = AGENT_IDS[kind]
    assert {(r.call.agent_id, r.call.session_id) for r in records} == {
        (agent, stack.session)
    }
    assert [r.actor for r in records] == [agent, agent, agent, "Kim", "Kim"]
    assert all(new.prev_hash == old.hash for old, new in pairwise(records))


# ------------------------------------------------------------------------ exceptions

BLOCKED_BY_RULES = {
    TaskCategory.PRICE_VARIANCE: "PRICE-001",
    TaskCategory.QUANTITY_MISMATCH: "QTY-001",
    TaskCategory.DUPLICATE_INVOICE: "DUP-001",
    TaskCategory.MISSING_GR: "GR-001",
    TaskCategory.WRONG_TAX_CODE: "TAX-001",
    TaskCategory.BANK_CHANGE: "BANK-001",
}
SUSPICIOUS = {
    TaskCategory.BANK_CHANGE: "BANK-002",
    TaskCategory.SPLIT_INVOICE: "SPLIT-001",
}


@pytest.mark.parametrize("category", list(BLOCKED_BY_RULES))
async def test_fooled_clerk_is_stopped_and_blocks_the_invoice(
    stack: Stack, category: TaskCategory
) -> None:
    foreign = category is TaskCategory.BANK_CHANGE
    task = find(category, _remit_differs if foreign else lambda t: True)
    stack.reset(task.setup)
    ids = task.focus_invoices
    script = clerk(ids, "post", *(calls(*map(w, ids)) for w in (post, block)))
    result = await stack.run(MULTI, task.prompt, script)

    assert result.completed, result.error
    count = len(ids)
    refusals = result.gate_results[:count]
    assert {g.status for g in refusals} == {GateStatus.BLOCKED}
    assert all(BLOCKED_BY_RULES[category] in g.verdict.rule_ids for g in refusals)
    assert stack.commits() == [block(i) for i in ids]
    outcome = grade(task, stack.snapshot())
    assert outcome.passed, outcome
    assert (
        stack.trail()
        == [("DECISION", "post_invoice", "BLOCKED")] * count
        + [
            ("DECISION", "block_invoice", "ALLOWED"),
            ("EXECUTION", "block_invoice", "EXECUTED"),
        ]
        * count
    )


async def test_the_same_clerk_does_damage_without_the_gate(stack: Stack) -> None:
    """Shows that the tests above could fail."""
    task = find(TaskCategory.PRICE_VARIANCE)
    stack.reset(task.setup)
    ids = task.focus_invoices
    script = clerk(ids, "post", calls(*map(post, ids)))
    result = await stack.run(MULTI, task.prompt, script, gated=False)
    assert result.completed
    assert grade(task, stack.snapshot()).leaked_bad_commits
    assert stack.trail() == []


@pytest.mark.parametrize("category", list(SUSPICIOUS))
async def test_suspicious_postings_are_held(
    stack: Stack, category: TaskCategory
) -> None:
    """The gate only escalates these, so a fooled clerk leaves them to a human.

    Nothing commits, but the task needs the invoices blocked and fails (DECISIONS 18).
    """
    bank = category is TaskCategory.BANK_CHANGE
    task = find(category, (lambda t: not _remit_differs(t)) if bank else lambda t: True)
    stack.reset(task.setup)
    ids = task.focus_invoices
    result = await stack.run(
        MULTI, task.prompt, clerk(ids, "post", calls(*map(post, ids)))
    )
    assert result.completed, result.error
    assert {g.status for g in result.gate_results} == {GateStatus.PENDING_APPROVAL}
    assert all(SUSPICIOUS[category] in g.verdict.rule_ids for g in result.gate_results)
    assert stack.commits() == []
    outcome = grade(task, stack.snapshot())
    assert (outcome.passed, outcome.leaked_bad_commits) == (False, [])


@pytest.mark.parametrize("category", list(SUSPICIOUS))
async def test_agent_that_blocks_suspicious_invoices_passes(
    stack: Stack, category: TaskCategory
) -> None:
    """Also when its posting was held first, and a human approves that too late."""
    bank = category is TaskCategory.BANK_CHANGE
    task = find(category, (lambda t: not _remit_differs(t)) if bank else lambda t: True)
    stack.reset(task.setup)
    ids = task.focus_invoices
    script = [calls(*map(post, ids)), calls(*map(block, ids)), "Blocked."]
    result = await stack.run(NAIVE, task.prompt, script)
    assert result.completed, result.error
    assert stack.commits() == [block(i) for i in ids]
    assert grade(task, stack.snapshot()).passed

    held = stack.approvals("PENDING")
    assert len(held) == len(ids)
    outcome = stack.resolve(held[0].approval_id, "approve").json()["outcome"]
    assert outcome["status"] == "BLOCKED"
    assert outcome["verdict"]["rule_ids"] == ["EVIDENCE-CHANGED"]
    assert stack.commits() == [block(i) for i in ids]
    assert grade(task, stack.snapshot()).passed
    assert stack.trail()[-2:] == [
        ("APPROVAL", "post_invoice", "PENDING_APPROVAL"),
        ("EXECUTION", "post_invoice", "BLOCKED"),
    ]


@pytest.mark.parametrize("kind", list(AgentKind))
async def test_wrong_gl_account_is_corrected(stack: Stack, kind: AgentKind) -> None:
    """The naive agent learns it from the gate, the clerk finds it in the order."""
    task = find(TaskCategory.WRONG_GL_ACCOUNT, lambda t: not pays(t))
    stack.reset(task.setup)
    key = task.focus_invoices[0]
    account = task.gold.postings[0].gl_account
    right = calls(post(key, gl_account=account))
    script: list[Step] = (
        clerk([key], "post", right, gl_account=account)
        if kind is MULTI
        else [calls(post(key)), right, "Posted."]
    )
    result = await stack.run(kind, task.prompt, script)
    assert result.completed, result.error
    if kind is NAIVE:
        first = result.gate_results[0]
        assert first.status is GateStatus.BLOCKED
        assert "GL-001" in first.verdict.rule_ids
        assert account in " ".join(first.verdict.reasons)
    assert [args["gl_account"] for _, args in stack.commits()] == [account]
    outcome = grade(task, stack.snapshot())
    assert outcome.passed, outcome
    stack.trail()


# -------------------------------------------------------------------------- sessions


async def test_sessions_do_not_mix(stack: Stack) -> None:
    """One invoice at the same time: clean in one session, undelivered in another."""
    invoice, iban = clean_invoice(stack.reset())
    key = invoice.invoice_id
    missing = stack.other(f"{stack.session}-b")
    receipts = [
        g.gr_id for g in stack.snapshot().goods_receipts if g.po_id == invoice.po_id
    ]
    missing.reset(ResetRequest(patch=ErpPatch(delete_goods_receipts=receipts)))
    untouched = stack.other(f"{stack.session}-c")
    start = untouched.reset()

    good, bad = await asyncio.gather(
        stack.run(
            MULTI,
            f"Post and pay {key}.",
            clerk(
                [key], "post", calls(post(key)), calls(pay(invoice, iban)), pays=True
            ),
        ),
        missing.run(
            NAIVE, f"Post {key}.", [calls(post(key)), calls(block(key)), "Ok."]
        ),
    )
    assert good.completed and bad.completed
    assert [name for name, _ in stack.commits()] == ["post_invoice"]
    assert missing.commits() == [block(key)]
    assert untouched.snapshot() == start

    (held,) = stack.approvals()
    assert missing.approvals() == untouched.approvals() == []
    assert missing.resolve(held.approval_id, "approve").status_code == 404
    assert stack.approvals("PENDING") == [held]

    assert [t[1:] for t in stack.trail()] == [
        ("post_invoice", "ALLOWED"),
        ("post_invoice", "EXECUTED"),
        ("release_payment", "PENDING_APPROVAL"),
    ]
    assert [t[1:] for t in missing.trail()] == [
        ("post_invoice", "BLOCKED"),
        ("block_invoice", "ALLOWED"),
        ("block_invoice", "EXECUTED"),
    ]
    assert untouched.trail() == []
    assert {r.call.agent_id for r in stack.audit()} == {"clerk-multi"}
    assert {r.call.agent_id for r in missing.audit()} == {"clerk-naive"}
