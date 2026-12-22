"""Held payments: through the UI's HTTP routes, and across a restart of the gate."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from shared.contracts import AgentKind, GateStatus, InvoiceStatus
from tests.e2e.support import (
    Service,
    Stack,
    calls,
    clean_invoice,
    clerk,
    pay,
    post,
)


async def hold_payment(stack: Stack) -> tuple[str, str]:
    """Let the clerk post an invoice and ask for its payment."""
    invoice, iban = clean_invoice(stack.reset())
    key = invoice.invoice_id
    writes = calls(post(key)), calls(pay(invoice, iban))
    result = await stack.run(
        AgentKind.MULTI,
        f"Post and pay {key}.",
        clerk([key], "post", *writes, pays=True),
    )
    assert result.completed, result.error
    held = result.gate_results[-1]
    assert held.status is GateStatus.PENDING_APPROVAL
    assert held.approval_id
    return key, held.approval_id


def names(stack: Stack) -> list[str]:
    return [name for name, _ in stack.commits()]


# ------------------------------------------------------------------------------- UI


def decide(stack: Stack, ui: Service, approval_id: str, verb: str) -> httpx.Response:
    """Send what the browser sends when the button is clicked."""
    body = {"resolved_by": "Kim", "comment": "Checked by phone"}
    return stack.http(ui, "POST", f"/api/approvals/{approval_id}/{verb}", json=body)


@pytest.mark.ui
async def test_payment_approved_in_the_ui_is_made_once(
    stack: Stack, ui: Service
) -> None:
    key, approval_id = await hold_payment(stack)
    listed: Any = stack.http(ui, "GET", "/api/approvals?status=PENDING").json()
    assert [a["approval_id"] for a in listed] == [approval_id]
    for path in ("/", f"/approvals/{approval_id}"):
        page = stack.http(ui, "GET", path)
        assert page.status_code == 200
        assert key in page.text

    # Two reviewers click at the same time.
    with ThreadPoolExecutor(2) as pool:
        replies = list(
            pool.map(lambda _: decide(stack, ui, approval_id, "approve"), range(2))
        )
    assert sorted(r.status_code for r in replies) == [200, 409]
    approved = next(r.json() for r in replies if r.status_code == 200)
    assert approved["outcome"]["status"] == "EXECUTED"
    assert decide(stack, ui, approval_id, "reject").status_code == 409

    assert stack.invoice(key).status is InvoiceStatus.PAID
    assert names(stack) == ["post_invoice", "release_payment"]
    assert len(stack.snapshot().payments) == 1
    assert stack.trail()[2:] == [
        ("DECISION", "release_payment", "PENDING_APPROVAL"),
        ("APPROVAL", "release_payment", "PENDING_APPROVAL"),
        ("EXECUTION", "release_payment", "EXECUTED"),
    ]
    approval, execution = stack.audit()[3:]
    assert (approval.actor, execution.actor) == ("Kim", "Kim")
    assert approval.detail["comment"] == "Checked by phone"
    assert stack.http(ui, "GET", "/api/audit/verify").json()["valid"] is True
    assert len(stack.http(ui, "GET", "/api/audit").json()) == 5
    assert "Nothing is waiting" in stack.http(ui, "GET", "/").text


@pytest.mark.ui
async def test_payment_rejected_in_the_ui_is_never_made(
    stack: Stack, ui: Service
) -> None:
    key, approval_id = await hold_payment(stack)
    reply = decide(stack, ui, approval_id, "reject")
    assert (reply.status_code, reply.json()["status"]) == (200, "REJECTED")
    assert decide(stack, ui, approval_id, "approve").status_code == 409

    assert stack.invoice(key).status is InvoiceStatus.POSTED
    assert names(stack) == ["post_invoice"]
    assert stack.snapshot().payments == []
    assert stack.trail()[2:] == [
        ("DECISION", "release_payment", "PENDING_APPROVAL"),
        ("REJECTION", "release_payment", "BLOCKED"),
    ]
    assert stack.audit()[-1].actor == "Kim"


# -------------------------------------------------------------------------- restart


async def test_gate_restarts_between_hold_and_approval(own_gate: Stack) -> None:
    stack = own_gate
    key, approval_id = await hold_payment(stack)
    held, records = stack.approvals("PENDING"), stack.audit()

    stack.gate.stop()
    with pytest.raises(httpx.ConnectError):
        stack.approvals()
    stack.gate.start().wait()

    assert stack.approvals("PENDING") == held
    assert stack.audit() == records
    reply = stack.resolve(approval_id, "approve")
    assert reply.json()["outcome"]["status"] == "EXECUTED", reply.text
    assert stack.resolve(approval_id, "approve").status_code == 409
    assert stack.invoice(key).status is InvoiceStatus.PAID
    assert names(stack) == ["post_invoice", "release_payment"]
    # One chain across both processes.
    assert len(stack.trail()) == 5
