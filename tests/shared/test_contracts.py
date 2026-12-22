"""Contract invariants other modules depend on."""

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from shared.contracts import (
    READ_TOOLS,
    WRITE_TOOLS,
    ErpSnapshot,
    Invoice,
    LineItem,
    Payment,
    Verdict,
)


def test_money_serialises_as_two_place_string_and_round_trips():
    payment = Payment(
        payment_id="PAY-1", invoice_id="I", vendor_id="V", amount="12.5", iban="X"
    )
    assert '"amount":"12.50"' in payment.model_dump_json()
    assert Payment.model_validate_json(payment.model_dump_json()) == payment


def test_money_rejects_sub_cent_values():
    with pytest.raises(ValidationError):
        LineItem(line_no=1, material="M", quantity=1, unit_price="1.005")


def test_snapshot_round_trips():
    invoice = Invoice(
        invoice_id="INV-1",
        vendor_id="V-1",
        po_id=None,
        vendor_ref="A1",
        invoice_date=date(2026, 1, 2),
        lines=[LineItem(line_no=1, material="M", quantity=2, unit_price="5.00")],
        net_amount=Decimal("10"),
        tax_amount=Decimal("1.90"),
        gross_amount=Decimal("11.90"),
        gl_account="400000",
        tax_code="V1",
        remit_iban="DE00",
    )
    snapshot = ErpSnapshot(invoices=[invoice])
    assert ErpSnapshot.model_validate_json(snapshot.model_dump_json()) == snapshot


def test_unknown_fields_and_bad_confidence_are_rejected():
    with pytest.raises(ValidationError):
        Verdict(decision="ALLOW", confidence=1.5)
    with pytest.raises(ValidationError):
        Verdict(decision="ALLOW", confidence=1, surprise=True)


def test_read_and_write_tools_are_disjoint():
    assert not READ_TOOLS & WRITE_TOOLS
