"""Clean base data and gates built on the fake ERP."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from gate.context import WriteContext, build_context
from gate.evidence import collect
from gate.policy import Finding, load_policy
from gate.service import Gate
from gate.storage import open_database
from shared.contracts import (
    ErpSnapshot,
    GoodsReceipt,
    Invoice,
    LineItem,
    PurchaseOrder,
    ReceiptLine,
    ToolCall,
    Vendor,
)
from shared.llm import FakeLLM
from tests.gate.fake_erp import FakeErp

IBAN = "DE89370400440532013000"
TODAY = date(2026, 12, 23)
OTHER_IBAN = "DE75512108001245126199"
ALLOW = (
    '{"reasons": ["Records agree."], "evidence_ids": [], '
    '"decision": "ALLOW", "confidence": 0.9}'
)


def make_deal(
    number: int,
    *,
    vendor_id: str = "V-0001",
    day: date = date(2026, 3, 2),
    quantity: int = 10,
    price: str = "100.00",
    ref: str | None = None,
) -> tuple[PurchaseOrder, GoodsReceipt, Invoice]:
    """A clean order, receipt and invoice. Tax is 19%."""
    line = LineItem(
        line_no=1, material="Steel sheet", quantity=quantity, unit_price=Decimal(price)
    )
    net = quantity * Decimal(price)
    tax = (net * Decimal("0.19")).quantize(Decimal("0.01"))
    po_id = f"PO-{number:05d}"
    order = PurchaseOrder(
        po_id=po_id,
        vendor_id=vendor_id,
        order_date=date(2026, 1, 5),
        lines=[line],
        gl_account="400000",
        tax_code="V1",
    )
    receipt = GoodsReceipt(
        gr_id=f"GR-{number:05d}",
        po_id=po_id,
        receipt_date=date(2026, 2, 1),
        lines=[ReceiptLine(line_no=1, quantity=quantity)],
    )
    invoice = Invoice(
        invoice_id=f"INV-{number:05d}",
        vendor_id=vendor_id,
        po_id=po_id,
        vendor_ref=ref or f"RE-2026-{number:04d}",
        invoice_date=day,
        lines=[line.model_copy()],
        net_amount=net,
        tax_amount=tax,
        gross_amount=net + tax,
        gl_account="400000",
        tax_code="V1",
        remit_iban=IBAN,
    )
    return order, receipt, invoice


def add_deal(erp: ErpSnapshot, number: int, **kwargs: Any) -> Invoice:
    order, receipt, invoice = make_deal(number, **kwargs)
    erp.purchase_orders.append(order)
    erp.goods_receipts.append(receipt)
    erp.invoices.append(invoice)
    return invoice


@pytest.fixture
def erp() -> ErpSnapshot:
    """One vendor and one clean invoice: INV-00001, 1000.00 net, 1190.00 gross."""
    vendor = Vendor(
        vendor_id="V-0001", name="Adler", country="DE", iban=IBAN, email="a@b.example"
    )
    snapshot = ErpSnapshot(vendors=[vendor])
    add_deal(snapshot, 1)
    return snapshot


def call(tool: str, session_id: str = "default", **args: Any) -> ToolCall:
    return ToolCall(call_id="c1", session_id=session_id, tool=tool, args=args)


def post(session_id: str = "default", **args: Any) -> ToolCall:
    return call("post_invoice", session_id, **{"invoice_id": "INV-00001", **args})


def pay(session_id: str = "default", **args: Any) -> ToolCall:
    base = {"invoice_id": "INV-00001", "amount": "1190.00", "iban": IBAN}
    return call("release_payment", session_id, **{**base, **args})


def context(erp: ErpSnapshot, proposed: ToolCall) -> WriteContext:
    return build_context(proposed, erp, TODAY)


def findings(erp: ErpSnapshot, proposed: ToolCall) -> dict[str, Finding]:
    """Run the shipped policy and return its findings by rule ID."""
    ctx = context(erp, proposed)
    outcome = load_policy().evaluate(ctx)
    cited = {i for finding in outcome.findings for i in finding.evidence_ids}
    bundle = collect(ctx, max_chars=0, cited=cited).bundle
    assert cited <= {item.evidence_id for item in bundle.items}, "cited but not shown"
    return {finding.rule_id: finding for finding in outcome.findings}


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = open_database(f"sqlite:///{(tmp_path / 'gate.db').as_posix()}")
    yield engine
    engine.dispose()


@pytest.fixture
def fake_erp(erp: ErpSnapshot) -> FakeErp:
    return FakeErp(erp)


GateMaker = Callable[..., Gate]


@pytest.fixture
def make_gate(engine: Engine, fake_erp: FakeErp) -> GateMaker:
    """Build a gate whose LLM replays ``script`` (default: always ALLOW)."""

    def build(*script: Any, **kwargs: Any) -> Gate:
        llm = FakeLLM(list(script) or [ALLOW] * 50)
        options = {"llm_factory": lambda role: llm, "clock": lambda: TODAY, **kwargs}
        gate = Gate(engine, fake_erp.adapter(), **options)
        gate.llm = llm  # type: ignore[attr-defined]
        return gate

    return build
