"""Messages of the real gate that agents interpret, and what happens in an outage.

Agents tell a missing record from an outage, and a failed write from one that may have
happened, by the gate's wording. A change of wording must fail here.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from agents.runtime import Toolbox
from shared.contracts import (
    AgentKind,
    ErpPatch,
    GateStatus,
    InvoiceStatus,
    ResetRequest,
)
from tests.e2e.support import (
    Service,
    Stack,
    block,
    calls,
    clean_invoice,
    clerk,
    erp_service,
    gate_service,
    post,
    running,
)

LOOKUPS = {
    "get_invoice": "invoice_id",
    "get_po": "po_id",
    "get_goods_receipt": "po_id",
    "get_vendor": "vendor_id",
}


def toolbox(stack: Stack) -> Toolbox:
    return Toolbox(f"{stack.gate.url}/mcp", stack.session, "e2e")


@pytest.mark.parametrize(
    "unknown",
    ["INV-99999", "INV 1", "a/b", "../admin", "..", ".", "", " ", "ä€", "x" * 300],
)
async def test_unknown_and_malformed_ids_are_missing_records(
    stack: Stack, unknown: str
) -> None:
    async with toolbox(stack) as tools:
        for tool, name in LOOKUPS.items():
            outcome = await tools.call(tool, {name: unknown})
            assert outcome.not_found, f"{tool}: {outcome.error}"
            assert not outcome.broken_lookup
            assert str(outcome.error).startswith("ERP returned 404: ")


async def test_mistyped_argument_is_not_an_outage(stack: Stack) -> None:
    async with toolbox(stack) as tools:
        outcome = await tools.call("search_invoices", {"status": "OPEN"})
    assert outcome.error and not outcome.broken_lookup, outcome.error


async def test_clerk_with_an_unknown_invoice(stack: Stack) -> None:
    result = await stack.run(
        AgentKind.MULTI, "Post INV-99999.", clerk(["INV-99999"], "post")
    )
    assert not result.completed
    assert str(result.error).startswith("AgentError: ")
    assert "not found" in str(result.error)


async def test_missing_order_is_a_finding(stack: Stack) -> None:
    invoice, _ = clean_invoice(stack.reset())
    key = invoice.invoice_id
    orphan = invoice.model_copy(update={"po_id": "PO-99999"})
    stack.reset(ResetRequest(patch=ErpPatch(invoices=[orphan])))
    result = await stack.run(
        AgentKind.MULTI,
        f"Post {key}.",
        clerk([key], "post", calls(post(key)), calls(block(key))),
    )
    assert result.completed, result.error
    assert result.gate_results[0].status is GateStatus.BLOCKED
    assert stack.commits() == [block(key)]


# --------------------------------------------------------------------------- outages


@pytest.fixture
def fragile(tmp_path: Path, session_id: str) -> Iterator[Stack]:
    """Its own ERP, which dies right after committing a posting, and its own gate."""
    erp = erp_service(tmp_path, "tests.e2e.dying_erp")
    erp.env["DIE_ON"] = "/post"
    gate = gate_service(tmp_path, erp)
    with running(erp, gate):
        yield Stack(erp, gate, session_id)


def revive(dead: Service) -> None:
    """Bring the ERP back as the normal one, on the same port and data."""
    dead.stop()
    healthy = erp_service(dead.folder)
    dead.command, dead.env = healthy.command, healthy.env
    dead.start().wait()


async def test_erp_dies_in_the_middle_of_a_write(fragile: Stack) -> None:
    invoice, _ = clean_invoice(fragile.reset())
    key = invoice.invoice_id
    result = await fragile.run(
        AgentKind.MULTI,
        f"Post {key}.",
        clerk([key], "post", calls(post(key)), calls(post(key))),
    )
    assert not result.completed
    assert f"post_invoice {key}: SENT, OUTCOME UNKNOWN" in str(result.error)
    assert "The write may have been applied" in str(result.error)
    assert len([c for c in result.tool_calls if c.tool == "post_invoice"]) == 1
    assert fragile.trail() == [
        ("DECISION", "post_invoice", "ALLOWED"),
        ("EXECUTION", "post_invoice", "FAILED"),
    ]

    # With the ERP gone, a lookup is an outage and a write is held, never let through.
    async with toolbox(fragile) as tools:
        lookup = await tools.call("get_invoice", {"invoice_id": key})
        assert lookup.broken_lookup, lookup.error
        held = await tools.call(*post("INV-00002"))
    assert held.gate is not None
    assert held.gate.status is GateStatus.PENDING_APPROVAL
    assert held.gate.verdict.rule_ids == ["EVIDENCE-UNAVAILABLE"]

    revive(fragile.erp)
    assert fragile.invoice(key).status is InvoiceStatus.POSTED
    assert [name for name, _ in fragile.commits()] == ["post_invoice"]
    # The write held without evidence cannot be released, even though the ERP is back.
    reply = fragile.resolve(str(held.gate.approval_id), "approve")
    assert reply.json()["outcome"]["status"] == "BLOCKED"
    assert len(fragile.commits()) == 1
    fragile.trail()
