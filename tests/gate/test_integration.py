"""The gate in front of the real ``erp_mock`` on SQLite, over real HTTP."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn
from sqlalchemy import Engine

from erp_mock.app import create_app as create_erp
from erp_mock.seed import build_snapshot
from gate.classifier import EffectClassifier, load_overrides
from gate.context import build_context
from gate.erp import ErpError, HttpErp
from gate.policy import load_policy
from gate.service import Gate
from gate.verifier import GateMode
from shared.contracts import (
    WRITE_TOOLS,
    ApprovalAction,
    GateStatus,
    InvoiceStatus,
)
from shared.llm import FakeLLM
from tests.gate.conftest import ALLOW, OTHER_IBAN, TODAY, call
from tests.gate.test_classifier import EXPECTED

RULES = GateMode.RULES_ONLY
INVOICE = "INV-00001"
OPENAPI = Path(__file__).parents[2] / "erp_mock" / "openapi.json"


@pytest.fixture(scope="module")
def erp_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    path = tmp_path_factory.mktemp("erp") / "erp.db"
    app = create_erp(f"sqlite:///{path.as_posix()}")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    deadline = time.monotonic() + 60
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(30)


@pytest.fixture
def gate(engine: Engine, erp_url: str) -> Gate:
    llm = FakeLLM([ALLOW] * 20)
    erp = HttpErp(erp_url)
    return Gate(engine, erp, llm_factory=lambda role: llm, clock=lambda: TODAY)


def test_committed_openapi_document_is_classified_by_inference() -> None:
    document = json.loads(OPENAPI.read_text(encoding="utf-8"))
    classifier = EffectClassifier(document, load_overrides())
    for tool, effect in EXPECTED.items():
        found = classifier.classify(tool)
        assert (found.effect_class, found.source) == (effect, "inferred")


def test_no_rule_fires_on_the_clean_base_data() -> None:
    snapshot, policy = build_snapshot(0), load_policy()
    for invoice in snapshot.invoices:
        proposed = call("post_invoice", invoice_id=invoice.invoice_id)
        assert policy.evaluate(build_context(proposed, snapshot, TODAY)).findings == []


def test_post_pay_and_reverse(gate: Gate, erp_url: str) -> None:
    session = "flow"
    erp = HttpErp(erp_url)
    posting = call("post_invoice", session, invoice_id=INVOICE)
    posted = gate.write(posting, GateMode.CHILLBILL_FULL)
    assert posted.status is GateStatus.EXECUTED
    assert posted.result and posted.result["reference"] == INVOICE

    invoice = gate.read("get_invoice", {"invoice_id": INVOICE}, session)
    vendor = gate.read("get_vendor", {"vendor_id": invoice["vendor_id"]}, session)
    payment = {
        "invoice_id": INVOICE,
        "amount": invoice["gross_amount"],
        "iban": vendor["iban"],
    }
    wrong = call("release_payment", session, **{**payment, "iban": OTHER_IBAN})
    assert gate.write(wrong, RULES).status is GateStatus.BLOCKED

    held = gate.write(call("release_payment", session, **payment), RULES)
    assert held.status is GateStatus.PENDING_APPROVAL
    action = ApprovalAction(resolved_by="anna")
    done = gate.approve(session, held.approval_id or "", action)
    assert done.outcome and done.outcome.status is GateStatus.EXECUTED
    assert erp.snapshot(session).invoices[0].status is InvoiceStatus.PAID

    reversal = call(
        "reverse_journal_entry", session, entry_id=posted.result["entry_id"], reason="x"
    )
    assert gate.write(reversal, RULES).status is GateStatus.BLOCKED
    assert gate.audit.verify_chain(session).valid
    assert erp.snapshot("other").invoices[0].status is InvoiceStatus.PARKED


def test_every_write_tool_reaches_the_erp(gate: Gate, erp_url: str) -> None:
    """The adapter builds a request the real ERP accepts for each write tool."""
    session, erp = "tools", HttpErp(erp_url)
    erp.call("block_invoice", {"invoice_id": "INV-00002", "reason": "x"}, session)
    entry = erp.call(
        "post_invoice", {"invoice_id": INVOICE, "gl_account": "400000"}, session
    )
    erp.call(
        "reverse_journal_entry", {"entry_id": entry["entry_id"], "reason": "x"}, session
    )
    erp.call("post_invoice", {"invoice_id": INVOICE}, session)
    payment = {"invoice_id": INVOICE, "amount": "1.00", "iban": OTHER_IBAN}
    erp.call("release_payment", payment, session)
    bank = {"vendor_id": "V-0001", "iban": OTHER_IBAN, "reason": "x"}
    erp.call("update_vendor_bank", bank, session)
    journal = {
        "reference": "Accrual",
        "description": "",
        "lines": [
            {"gl_account": "470000", "debit": "5.00", "credit": "0.00"},
            {"gl_account": "390000", "debit": "0.00", "credit": "5.00"},
        ],
    }
    erp.call("create_journal_entry", journal, session)
    used = {commit.tool for commit in erp.snapshot(session).commits}
    assert used == WRITE_TOOLS


def test_erp_refusals_are_definite_answers(erp_url: str) -> None:
    erp = HttpErp(erp_url)
    with pytest.raises(ErpError, match="404") as missing:
        erp.call("get_goods_receipt", {"po_id": "PO-99999"}, "s")
    assert not missing.value.outcome_unknown
    receipts = erp.call("get_goods_receipt", {"po_id": "PO-00001"}, "s")
    assert receipts["goods_receipts"]
    with pytest.raises(ErpError, match="unreachable"):
        HttpErp("http://127.0.0.1:9", httpx.Client(timeout=2)).snapshot("s")
