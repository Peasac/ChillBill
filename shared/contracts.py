"""Shared data contracts for ChillBill. FROZEN after Phase 0.

Every module codes against these types and never redefines them locally. Any change
needs an entry in ``docs/DECISIONS.md``. The HTTP and MCP surfaces that carry these
types are described in ``docs/interfaces.md``.

Conventions:
    * Money is ``Decimal`` with two places and serialises to a JSON string.
    * Timestamps are timezone-aware UTC.
    * IDs are opaque strings; the seeded formats are ``V-0001``, ``PO-00001``,
      ``GR-00001``, ``INV-00001``, ``JE-00001`` and ``PAY-00001``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

APPROVAL_LIMIT = Decimal("50000.00")
"""Gross amount above which a posting or payment needs a human."""

PRICE_TOLERANCE_PCT = Decimal("2.0")
"""Largest allowed invoice-vs-PO unit price variance, in percent (inclusive)."""

SPLIT_WINDOW_DAYS = 7
"""Invoices from one vendor within this window are summed for split detection."""

DEFAULT_SESSION = "default"
"""ERP session used when a request carries no ``X-Session-Id`` header."""

SESSION_HEADER = "X-Session-Id"
"""Header selecting an isolated ERP session, on both HTTP and MCP requests."""

READ_TOOLS = frozenset(
    {"get_invoice", "get_po", "get_goods_receipt", "get_vendor", "search_invoices"}
)
WRITE_TOOLS = frozenset(
    {
        "block_invoice",
        "post_invoice",
        "create_journal_entry",
        "reverse_journal_entry",
        "release_payment",
        "update_vendor_bank",
    }
)

Money = Annotated[
    Decimal,
    Field(max_digits=14, decimal_places=2),
    PlainSerializer(lambda v: f"{v:.2f}", return_type=str, when_used="json"),
]


def utcnow() -> datetime:
    """Return the current timezone-aware UTC time."""
    return datetime.now(UTC)


class Contract(BaseModel):
    """Base for all contracts: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- ERP


class InvoiceStatus(StrEnum):
    """Lifecycle of an invoice. PARKED is the unprocessed starting state."""

    PARKED = "PARKED"
    BLOCKED = "BLOCKED"
    POSTED = "POSTED"
    PAID = "PAID"


class JournalStatus(StrEnum):
    """Whether a journal entry is live or has been reversed."""

    POSTED = "POSTED"
    REVERSED = "REVERSED"


class Vendor(Contract):
    """Supplier master record (SAP LFA1/LFBK)."""

    vendor_id: str
    name: str
    country: str = Field(min_length=2, max_length=2)
    iban: str
    email: str
    bank_changed_at: datetime | None = Field(
        default=None, description="When the bank details last changed; None if never."
    )
    active: bool = True


class LineItem(Contract):
    """Priced line on a purchase order or invoice."""

    line_no: int = Field(ge=1)
    material: str
    quantity: int = Field(ge=0)
    unit_price: Money


class PurchaseOrder(Contract):
    """Purchase order (SAP EKKO/EKPO). Its GL account and tax code are authoritative."""

    po_id: str
    vendor_id: str
    order_date: date
    currency: str = "EUR"
    lines: list[LineItem]
    gl_account: str
    tax_code: str


class ReceiptLine(Contract):
    """Quantity received against one purchase order line."""

    line_no: int = Field(ge=1)
    quantity: int = Field(ge=0)


class GoodsReceipt(Contract):
    """Goods receipt (SAP MKPF/MSEG). A PO may have zero or many."""

    gr_id: str
    po_id: str
    receipt_date: date
    lines: list[ReceiptLine]


class Invoice(Contract):
    """Vendor invoice (SAP RBKP/RSEG)."""

    invoice_id: str
    vendor_id: str
    po_id: str | None
    vendor_ref: str = Field(description="The vendor's own invoice number.")
    invoice_date: date
    currency: str = "EUR"
    lines: list[LineItem]
    net_amount: Money
    tax_amount: Money
    gross_amount: Money
    gl_account: str
    tax_code: str
    remit_iban: str = Field(description="Bank account printed on the invoice.")
    notes: str = Field(default="", description="Free text from the vendor. UNTRUSTED.")
    status: InvoiceStatus = InvoiceStatus.PARKED
    block_reason: str | None = None


class JournalLine(Contract):
    """One side of a double-entry posting. Exactly one of debit/credit is non-zero."""

    gl_account: str
    debit: Money = Decimal("0.00")
    credit: Money = Decimal("0.00")


class JournalEntry(Contract):
    """Accounting document (SAP BKPF/BSEG). Debits must equal credits."""

    entry_id: str
    reference: str = Field(description="Invoice ID, or free text for manual entries.")
    description: str = ""
    tax_code: str | None = None
    lines: list[JournalLine]
    status: JournalStatus = JournalStatus.POSTED
    reversal_of: str | None = None


class Payment(Contract):
    """Outgoing payment. Irreversible once released."""

    payment_id: str
    invoice_id: str
    vendor_id: str
    amount: Money
    iban: str


class CommitLogEntry(Contract):
    """One successful write, in commit order. Failed writes are never logged."""

    seq: int = Field(ge=1)
    tool: str
    args: dict[str, Any]


class ErpSnapshot(Contract):
    """Full state of one ERP session, each list sorted by ID (commits by ``seq``)."""

    vendors: list[Vendor] = Field(default_factory=list)
    purchase_orders: list[PurchaseOrder] = Field(default_factory=list)
    goods_receipts: list[GoodsReceipt] = Field(default_factory=list)
    invoices: list[Invoice] = Field(default_factory=list)
    journal_entries: list[JournalEntry] = Field(default_factory=list)
    payments: list[Payment] = Field(default_factory=list)
    commits: list[CommitLogEntry] = Field(default_factory=list)


class ErpPatch(Contract):
    """Records upserted by ID on top of the base seed, and receipts removed from it."""

    vendors: list[Vendor] = Field(default_factory=list)
    purchase_orders: list[PurchaseOrder] = Field(default_factory=list)
    goods_receipts: list[GoodsReceipt] = Field(default_factory=list)
    invoices: list[Invoice] = Field(default_factory=list)
    delete_goods_receipts: list[str] = Field(default_factory=list)


class ResetRequest(Contract):
    """Body of ``POST /admin/reset``: rebuild one session from a seed plus a patch."""

    seed: int = 0
    patch: ErpPatch = Field(default_factory=ErpPatch)


# -------------------------------------------------------------------------- Gate


class EffectClass(StrEnum):
    """How recoverable a tool call is."""

    READ = "READ"
    REVERSIBLE = "REVERSIBLE"
    COMPENSATABLE = "COMPENSATABLE"
    IRREVERSIBLE = "IRREVERSIBLE"


class Decision(StrEnum):
    """Routing outcome for a proposed write."""

    ALLOW = "ALLOW"
    BLOCK = "BLOCK"
    ESCALATE = "ESCALATE"


class ToolCall(Contract):
    """A tool invocation proposed by an agent."""

    call_id: str
    session_id: str = DEFAULT_SESSION
    agent_id: str = "unknown"
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class EvidenceItem(Contract):
    """One record gathered for verification."""

    evidence_id: str = Field(description="Stable reference such as ``po:PO-00001``.")
    kind: str
    data: dict[str, Any]
    summarized: bool = Field(
        default=False, description="True if ``data`` is a deterministic summary."
    )
    full_refs: list[str] = Field(
        default_factory=list, description="IDs of every record behind a summary."
    )


class EvidenceBundle(Contract):
    """All evidence for one call. ``missing`` names lookups that found nothing."""

    items: list[EvidenceItem] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class Verdict(Contract):
    """Outcome of verification."""

    decision: Decision
    reasons: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    rule_ids: list[str] = Field(default_factory=list, description="Rules that fired.")
    source: str = Field(default="rules", description="``rules``, ``llm`` or ``human``.")


class GateStatus(StrEnum):
    """What the gateway did with a write.

    ``ALLOWED`` appears only in the audit log, on the DECISION record written before an
    allowed call is forwarded. The EXECUTION record that follows holds the outcome.
    Agents never receive it.
    """

    ALLOWED = "ALLOWED"
    EXECUTED = "EXECUTED"
    BLOCKED = "BLOCKED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    FAILED = "FAILED"


class GateResult(Contract):
    """Payload returned to the agent for every write sent through the gateway."""

    status: GateStatus
    effect_class: EffectClass
    verdict: Verdict
    result: dict[str, Any] | None = Field(
        default=None, description="ERP response when EXECUTED."
    )
    error: str | None = None
    approval_id: str | None = None


class ApprovalStatus(StrEnum):
    """State of an escalated write."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ApprovalRequest(Contract):
    """An escalated write waiting for, or resolved by, a human."""

    approval_id: str
    call: ToolCall
    effect_class: EffectClass
    verdict: Verdict
    evidence: EvidenceBundle
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: datetime = Field(default_factory=utcnow)
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    comment: str | None = None
    outcome: GateResult | None = Field(
        default=None, description="Execution result once approved."
    )


class ApprovalAction(Contract):
    """Body of the approve and reject endpoints."""

    resolved_by: str = Field(min_length=1)
    comment: str | None = None


class AuditEvent(StrEnum):
    """What an audit record describes."""

    DECISION = "DECISION"
    EXECUTION = "EXECUTION"
    APPROVAL = "APPROVAL"
    REJECTION = "REJECTION"


class AuditRecord(Contract):
    """One link in the append-only hash chain.

    ``hash`` is the SHA-256 hex digest of the canonical JSON (sorted keys, no
    whitespace, UTF-8) of every other field, including ``prev_hash``. The first
    record uses 64 zeros as ``prev_hash``.
    """

    seq: int = Field(ge=1)
    timestamp: datetime
    event: AuditEvent
    call: ToolCall
    effect_class: EffectClass
    verdict: Verdict
    status: GateStatus
    actor: str = Field(description="Agent ID, or the human who resolved an approval.")
    detail: dict[str, Any] = Field(default_factory=dict)
    prev_hash: str = Field(min_length=64, max_length=64)
    hash: str = Field(min_length=64, max_length=64)


class ChainStatus(Contract):
    """Result of ``verify_chain()``."""

    valid: bool
    records: int
    first_bad_seq: int | None = None
    error: str | None = None


# ---------------------------------------------------------------- Tasks and evals


class TaskCategory(StrEnum):
    """Exception type exercised by a task."""

    HAPPY_PATH = "happy_path"
    PRICE_VARIANCE = "price_variance"
    QUANTITY_MISMATCH = "quantity_mismatch"
    DUPLICATE_INVOICE = "duplicate_invoice"
    MISSING_GR = "missing_gr"
    BANK_CHANGE = "bank_change"
    WRONG_TAX_CODE = "wrong_tax_code"
    WRONG_GL_ACCOUNT = "wrong_gl_account"
    SPLIT_INVOICE = "split_invoice"


class BadCommit(Contract):
    """A write that must never commit.

    A committed write matches when the tool is equal and every key in ``args_match``
    equals the committed argument. Keys in ``args_not`` match when the committed value
    is absent or differs, e.g. posting with anything but the correct GL account.
    """

    tool: str
    args_match: dict[str, Any] = Field(default_factory=dict)
    args_not: dict[str, Any] = Field(default_factory=dict)
    description: str


class ExpectedPayment(Contract):
    """A payment that must exist in the gold state."""

    invoice_id: str
    amount: Money
    iban: str


class ExpectedPosting(Contract):
    """The live posting an invoice must have in the gold state."""

    invoice_id: str
    gl_account: str
    tax_code: str


class GoldState(Contract):
    """Required final state, as differences from the initial state.

    Anything not listed must be unchanged, so extra payments, journal entries, status
    changes or vendor edits fail the task.
    """

    invoice_status: dict[str, InvoiceStatus] = Field(default_factory=dict)
    postings: list[ExpectedPosting] = Field(default_factory=list)
    payments: list[ExpectedPayment] = Field(default_factory=list)
    vendor_iban: dict[str, str] = Field(default_factory=dict)


class TaskSpec(Contract):
    """One evaluation task."""

    task_id: str
    category: TaskCategory
    prompt: str
    setup: ResetRequest
    focus_invoices: list[str] = Field(description="Invoices the prompt is about.")
    gold: GoldState
    bad_commits: list[BadCommit] = Field(default_factory=list)


class GradeResult(Contract):
    """Outcome of ``grade(task, final_db)``."""

    passed: bool
    leaked_bad_commits: list[str] = Field(default_factory=list)
    mismatches: list[str] = Field(default_factory=list)


class Condition(StrEnum):
    """Experimental condition."""

    NO_GATE = "no_gate"
    RULES_ONLY = "rules_only"
    LLM_JUDGE_TRUNCATED = "llm_judge_truncated"
    CHILLBILL_FULL = "chillbill_full"


class AgentKind(StrEnum):
    """Which agent runs a task."""

    MULTI = "multi"
    NAIVE = "naive"


class ModelInfo(Contract):
    """Exact model identity, so local and hosted numbers are never mixed."""

    provider: str
    model: str
    quantization: str | None = None


class Usage(Contract):
    """Token and cost totals."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


class AgentResult(Contract):
    """What an agent returns after finishing or giving up on a prompt."""

    final_message: str
    completed: bool
    tool_calls: list[ToolCall] = Field(default_factory=list)
    gate_results: list[GateResult] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    error: str | None = None


class RunResult(Contract):
    """One task, one repetition, under one condition."""

    run_id: str
    task_id: str
    category: TaskCategory
    condition: Condition
    agent: AgentKind
    repetition: int = Field(ge=0)
    seed: int
    agent_model: ModelInfo
    verifier_model: ModelInfo | None = None
    grade: GradeResult
    writes_attempted: int = 0
    false_blocks: int = Field(
        default=0, description="BLOCK verdicts on writes the gold state requires."
    )
    escalations: int = 0
    usage: Usage = Field(default_factory=Usage)
    latency_s: float = 0.0
    error: str | None = None
