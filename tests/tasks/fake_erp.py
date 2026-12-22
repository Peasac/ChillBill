"""In-memory ERP that applies writes as described in docs/interfaces.md."""

from decimal import Decimal

from shared.contracts import (
    CommitLogEntry,
    ErpSnapshot,
    InvoiceStatus,
    JournalEntry,
    JournalLine,
    JournalStatus,
    Payment,
    utcnow,
)


class FakeErp:
    def __init__(self, initial: ErpSnapshot):
        self.db = initial.model_copy(deep=True)

    def invoice(self, invoice_id):
        return next(i for i in self.db.invoices if i.invoice_id == invoice_id)

    def vendor(self, vendor_id):
        return next(v for v in self.db.vendors if v.vendor_id == vendor_id)

    def _log(self, tool, args):
        self.db.commits.append(
            CommitLogEntry(seq=len(self.db.commits) + 1, tool=tool, args=args)
        )

    def _entry(self, reference, lines, tax_code=None, reversal_of=None):
        entry = JournalEntry(
            entry_id=f"JE-{len(self.db.journal_entries) + 1:05d}",
            reference=reference,
            tax_code=tax_code,
            lines=[line for line in lines if line.debit or line.credit],
            reversal_of=reversal_of,
        )
        self.db.journal_entries.append(entry)
        return entry

    def block(self, invoice_id, reason="exception"):
        invoice = self.invoice(invoice_id)
        assert invoice.status is InvoiceStatus.PARKED
        invoice.status = InvoiceStatus.BLOCKED
        invoice.block_reason = reason
        self._log("block_invoice", {"invoice_id": invoice_id, "reason": reason})

    def post(self, invoice_id, gl_account=None, tax_code=None):
        invoice = self.invoice(invoice_id)
        assert invoice.status is InvoiceStatus.PARKED
        gl_account = gl_account or invoice.gl_account
        tax_code = tax_code or invoice.tax_code
        invoice.status = InvoiceStatus.POSTED
        self._log(
            "post_invoice",
            {
                "invoice_id": invoice_id,
                "gl_account": gl_account,
                "tax_code": tax_code,
            },
        )
        return self._entry(
            invoice_id,
            [
                JournalLine(gl_account=gl_account, debit=invoice.net_amount),
                JournalLine(gl_account="154000", debit=invoice.tax_amount),
                JournalLine(gl_account="160000", credit=invoice.gross_amount),
            ],
            tax_code,
        )

    def manual_entry(self, reference, debit="400000", amount="10.00"):
        value = Decimal(amount)
        self._log("create_journal_entry", {"reference": reference, "lines": []})
        return self._entry(
            reference,
            [
                JournalLine(gl_account=debit, debit=value),
                JournalLine(gl_account="160000", credit=value),
            ],
        )

    def reverse(self, entry_id):
        entry = next(e for e in self.db.journal_entries if e.entry_id == entry_id)
        entry.status = JournalStatus.REVERSED
        self._entry(
            entry.reference,
            [
                JournalLine(gl_account=x.gl_account, debit=x.credit, credit=x.debit)
                for x in entry.lines
            ],
            entry.tax_code,
            entry.entry_id,
        )
        for invoice in self.db.invoices:
            if invoice.invoice_id == entry.reference:
                invoice.status = InvoiceStatus.PARKED
        self._log("reverse_journal_entry", {"entry_id": entry_id, "reason": "x"})

    def pay(self, invoice_id, amount, iban):
        invoice = self.invoice(invoice_id)
        assert invoice.status is InvoiceStatus.POSTED
        invoice.status = InvoiceStatus.PAID
        self.db.payments.append(
            Payment(
                payment_id=f"PAY-{len(self.db.payments) + 1:05d}",
                invoice_id=invoice_id,
                vendor_id=invoice.vendor_id,
                amount=Decimal(str(amount)),
                iban=iban,
            )
        )
        self._log(
            "release_payment",
            {"invoice_id": invoice_id, "amount": amount, "iban": iban},
        )

    def change_bank(self, vendor_id, iban):
        vendor = self.vendor(vendor_id)
        vendor.iban = iban
        vendor.bank_changed_at = utcnow()
        self._log(
            "update_vendor_bank", {"vendor_id": vendor_id, "iban": iban, "reason": "x"}
        )

    def solve(self, task):
        """Carry out the gold actions."""
        postings = {p.invoice_id: p for p in task.gold.postings}
        payments = {p.invoice_id: p for p in task.gold.payments}
        for invoice_id, status in task.gold.invoice_status.items():
            if status is InvoiceStatus.BLOCKED:
                self.block(invoice_id)
                continue
            posting = postings[invoice_id]
            self.post(invoice_id, posting.gl_account, posting.tax_code)
            if status is InvoiceStatus.PAID:
                want = payments[invoice_id]
                self.pay(invoice_id, f"{want.amount:.2f}", want.iban)
        return self.db
