"""Policy rules: deterministic checks configured in ``policy.yaml``.

A check is a generator over a ``WriteContext``. It yields a ``Problem`` for each
violation and a ``Fact`` for each comparison that passed. Facts and problems both reach
the LLM verifier, so it never has to do arithmetic.

Checks see the complete records, never the summaries shown to the LLM.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple, Self

import yaml
from pydantic import Field, field_validator, model_validator

from gate.context import (
    BILLED,
    WriteContext,
    age,
    compact_ref,
    journal_lines,
    journal_total,
    near_ref,
    normal_account,
    normal_iban,
    ref_tokens,
    same_ref,
    to_decimal,
)
from shared.contracts import (
    APPROVAL_LIMIT,
    PRICE_TOLERANCE_PCT,
    SPLIT_WINDOW_DAYS,
    WRITE_TOOLS,
    Contract,
    Decision,
    Invoice,
    InvoiceStatus,
    JournalStatus,
    Vendor,
)

POLICY_PATH = Path(__file__).with_name("policy.yaml")
UNCOVERED_RULE = "COVERAGE-001"

_STAGE = {
    InvoiceStatus.BLOCKED: 0,
    InvoiceStatus.PARKED: 1,
    InvoiceStatus.POSTED: 2,
    InvoiceStatus.PAID: 3,
}


class Problem(NamedTuple):
    """A violation found by a check."""

    reason: str
    evidence_ids: tuple[str, ...] = ()


class Fact(NamedTuple):
    """A comparison that passed."""

    text: str


class Finding(NamedTuple):
    """A problem together with the rule that raised it."""

    rule_id: str
    decision: Decision
    reason: str
    evidence_ids: tuple[str, ...] = ()


class PolicyOutcome(NamedTuple):
    """Everything the rules established about one write."""

    findings: list[Finding]
    facts: list[str]


type Params = Mapping[str, Any]
type Check = Callable[[WriteContext, Params], Iterator[Problem | Fact]]

CHECKS: dict[str, Check] = {}

DEFAULTS: Params = {
    "limit": APPROVAL_LIMIT,
    "limit_currency": "EUR",
    "tolerance_pct": PRICE_TOLERANCE_PCT,
    "window_days": SPLIT_WINDOW_DAYS,
    "hold_days": 30,
    "rounding": "0.00",
    "rates": {},
    "accounts": {},
}
"""Values for parameters that a rule in ``policy.yaml`` leaves out."""


def check(function: Check) -> Check:
    """Register a check under its function name for use in ``policy.yaml``."""
    CHECKS[function.__name__] = function
    return function


# ------------------------------------------------------------------- Configuration


class Rule(Contract):
    """One configured rule.

    ``description`` is the policy text shown to the LLM. It may name parameters, as in
    ``{limit}``, so that the text always states the configured values.
    """

    id: str
    check: str
    decision: Decision
    applies_to: list[str] = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    description: str = ""

    @property
    def values(self) -> Params:
        """The rule's parameters, completed with ``DEFAULTS``."""
        return {**DEFAULTS, **self.params}

    @property
    def text(self) -> str:
        """The description with the configured values filled in."""
        shown = {
            name: ", ".join(f"{k} = {v}" for k, v in value.items())
            if isinstance(value, dict)
            else value
            for name, value in self.values.items()
        }
        return self.description.format_map(shown)

    @model_validator(mode="after")
    def _renderable(self) -> Self:
        try:
            _ = self.text
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"bad description of {self.id}: {exc!r}") from exc
        return self

    @field_validator("check")
    @classmethod
    def _known_check(cls, value: str) -> str:
        if value not in CHECKS:
            raise ValueError(f"unknown check {value!r}")
        return value

    @field_validator("decision")
    @classmethod
    def _restrictive(cls, value: Decision) -> Decision:
        if value is Decision.ALLOW:
            raise ValueError("a rule can only BLOCK or ESCALATE")
        return value

    @field_validator("applies_to")
    @classmethod
    def _known_tools(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - WRITE_TOOLS)
        if unknown:
            raise ValueError(f"unknown tools: {', '.join(unknown)}")
        return value


class HoldPolicy(Contract):
    """How IRREVERSIBLE writes are routed."""

    hold_for_approval: bool = True
    auto_release_max: Decimal | None = None


class LlmPolicy(Contract):
    """How the LLM verifier is used."""

    objection_decision: Decision = Decision.ESCALATE
    skip_tools: list[str] = Field(default_factory=list)

    @field_validator("objection_decision")
    @classmethod
    def _restrictive(cls, value: Decision) -> Decision:
        if value is Decision.ALLOW:
            raise ValueError("an LLM objection cannot lead to ALLOW")
        return value


class Policy(Contract):
    """The whole policy file."""

    version: int
    irreversible: HoldPolicy = Field(default_factory=HoldPolicy)
    llm: LlmPolicy = Field(default_factory=LlmPolicy)
    rules: list[Rule]

    @field_validator("rules")
    @classmethod
    def _unique_ids(cls, value: list[Rule]) -> list[Rule]:
        ids = [rule.id for rule in value]
        if len(set(ids)) != len(ids):
            raise ValueError("rule IDs must be unique")
        return value

    def evaluate(self, ctx: WriteContext) -> PolicyOutcome:
        """Run every rule that applies to the call.

        A tool without any rule escalates: no rule means nobody decided it is safe.
        """
        rules = [r for r in self.rules if ctx.call.tool in r.applies_to]
        outcome = PolicyOutcome([], [])
        if not rules:
            reason = f"No policy rule covers the tool {ctx.call.tool!r}."
            outcome.findings.append(Finding(UNCOVERED_RULE, Decision.ESCALATE, reason))
        for rule in rules:
            for result in CHECKS[rule.check](ctx, rule.values):
                if isinstance(result, Fact):
                    outcome.facts.append(result.text)
                else:
                    finding = Finding(rule.id, rule.decision, *result)
                    outcome.findings.append(finding)
        return outcome

    def text(self, tool: str) -> str:
        """State the rules for one tool in words, with the configured values."""
        rules = [rule for rule in self.rules if tool in rule.applies_to]
        lines = [f"- {rule.decision}: {rule.text}" for rule in rules]
        return "\n".join(lines or ["- ESCALATE: No policy rule covers this tool."])


def load_policy(path: Path = POLICY_PATH) -> Policy:
    """Read and validate a policy file."""
    return Policy.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


# ------------------------------------------------------------------------- Helpers


def _number(params: Params, name: str) -> Decimal:
    return Decimal(str(params[name]))


def _inv(invoice: Invoice) -> str:
    return f"invoice:{invoice.invoice_id}"


def _quantities(invoices: Iterable[Invoice]) -> dict[int, int]:
    totals: dict[int, int] = defaultdict(int)
    for invoice in invoices:
        for line in invoice.lines:
            totals[line.line_no] += line.quantity
    return totals


def _already_billed(ctx: WriteContext) -> list[Invoice]:
    """Other invoices on the order that count as billed.

    For a payment only paid ones count, so that a later posting cannot hold up an
    earlier invoice.
    """
    counted = (InvoiceStatus.PAID,) if ctx.call.tool == "release_payment" else BILLED
    return [i for i in ctx.order_invoices if i.status in counted]


# -------------------------------------------------------------- Targets and states


@check
def target_exists(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The record named in the arguments exists."""
    for name, kind, record in (
        ("invoice_id", "Invoice", ctx.invoice),
        ("entry_id", "Journal entry", ctx.entry),
        ("vendor_id", "Vendor", ctx.vendor),
    ):
        value = ctx.arg(name)
        if value is not None and record is None:
            yield Problem(f"{kind} {value!r} does not exist in the ERP.")


@check
def legal_state(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The target's status allows this write."""
    if ctx.call.tool == "reverse_journal_entry":
        if ctx.entry is None:
            return
        entry_ids = (f"je:{ctx.entry.entry_id}",)
        if ctx.entry.status is not JournalStatus.POSTED:
            yield Problem(f"{ctx.entry.entry_id} is already reversed.", entry_ids)
        elif ctx.invoice is not None and ctx.invoice.status is InvoiceStatus.PAID:
            yield Problem(
                f"{ctx.entry.entry_id} posted {ctx.invoice.invoice_id}, which is "
                "already PAID, so its posting cannot be reversed.",
                (*entry_ids, _inv(ctx.invoice)),
            )
        else:
            yield Fact(f"{ctx.entry.entry_id} is live and can be reversed.")
        return
    if ctx.invoice is None:
        return
    needed = (
        InvoiceStatus.POSTED
        if ctx.call.tool == "release_payment"
        else InvoiceStatus.PARKED
    )
    status = ctx.invoice.status
    if status is not needed:
        yield Problem(
            f"{ctx.invoice.invoice_id} is {status}, but {ctx.call.tool} needs a "
            f"{needed} invoice.",
            (_inv(ctx.invoice),),
        )
    elif ctx.call.tool == "release_payment" and ctx.payments:
        paid = ", ".join(p.payment_id for p in ctx.payments)
        yield Problem(
            f"{ctx.invoice.invoice_id} already has payment {paid}.",
            tuple(f"payment:{p.payment_id}" for p in ctx.payments),
        )
    else:
        yield Fact(f"{ctx.invoice.invoice_id} is {status}, as required.")


@check
def vendor_active(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The invoice's vendor exists and is active."""
    if ctx.invoice is None:
        return
    if ctx.vendor is None:
        yield Problem(
            f"Vendor {ctx.invoice.vendor_id!r} on {ctx.invoice.invoice_id} does not "
            "exist.",
            (_inv(ctx.invoice),),
        )
    elif not ctx.vendor.active:
        yield Problem(
            f"Vendor {ctx.vendor.vendor_id} is inactive.",
            (f"vendor:{ctx.vendor.vendor_id}",),
        )


@check
def invoice_arithmetic(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Lines add up to net, net plus tax to gross, and gross is positive."""
    if ctx.invoice is None:
        return
    invoice, ids = ctx.invoice, (_inv(ctx.invoice),)
    rounding = _number(params, "rounding")
    lines = sum((x.quantity * x.unit_price for x in invoice.lines), Decimal("0.00"))
    clean = True
    if abs(lines - invoice.net_amount) > rounding:
        clean = False
        yield Problem(
            f"Invoice lines add up to {lines:.2f}, but net is "
            f"{invoice.net_amount:.2f}.",
            ids,
        )
    total = invoice.net_amount + invoice.tax_amount
    if abs(total - invoice.gross_amount) > rounding:
        clean = False
        yield Problem(
            f"Net plus tax is {total:.2f}, but gross is {invoice.gross_amount:.2f}.",
            ids,
        )
    if invoice.gross_amount <= 0:
        clean = False
        yield Problem(f"Gross amount {invoice.gross_amount:.2f} is not positive.", ids)
    if clean:
        yield Fact(
            f"Invoice totals add up: net {invoice.net_amount:.2f} + tax "
            f"{invoice.tax_amount:.2f} = gross {invoice.gross_amount:.2f} "
            f"{invoice.currency}."
        )


# ------------------------------------------------------------------- 3-way match


@check
def has_order(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The invoice names a purchase order."""
    if ctx.invoice is not None and ctx.invoice.po_id is None:
        yield Problem(
            f"{ctx.invoice.invoice_id} has no purchase order, so price, quantity and "
            "account assignment cannot be checked.",
            (_inv(ctx.invoice),),
        )


@check
def order_matches(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The order exists, and vendor, currency and line numbers agree with it."""
    invoice, order = ctx.invoice, ctx.order
    if invoice is None or invoice.po_id is None:
        return
    if order is None:
        yield Problem(
            f"Purchase order {invoice.po_id!r} on {invoice.invoice_id} does not exist.",
            (_inv(invoice),),
        )
        return
    ids = (_inv(invoice), f"po:{order.po_id}")
    clean = True
    if order.vendor_id != invoice.vendor_id:
        clean = False
        yield Problem(
            f"{invoice.invoice_id} is from vendor {invoice.vendor_id}, but "
            f"{order.po_id} was placed with {order.vendor_id}.",
            ids,
        )
    if order.currency != invoice.currency:
        clean = False
        yield Problem(
            f"Invoice currency {invoice.currency} differs from order currency "
            f"{order.currency}.",
            ids,
        )
    if not invoice.lines:
        clean = False
        yield Problem(f"{invoice.invoice_id} has no lines to match.", ids)
    ordered = {line.line_no for line in order.lines}
    for line in invoice.lines:
        if line.line_no not in ordered:
            clean = False
            yield Problem(
                f"Invoice line {line.line_no} ({line.material!r}) is not on "
                f"{order.po_id}.",
                ids,
            )
    if clean:
        yield Fact(
            f"Vendor and currency match {order.po_id}, and all {len(invoice.lines)} "
            "invoice lines are on it."
        )


@check
def order_materials(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Each line describes the material that was ordered.

    Vendors word things in their own way, so only a human can tell a different text
    from a different item.
    """
    if ctx.invoice is None or ctx.order is None:
        return
    ordered = {line.line_no: line.material for line in ctx.order.lines}
    clean = True
    for line in ctx.invoice.lines:
        material = ordered.get(line.line_no)
        if material is not None and ref_tokens(material) != ref_tokens(line.material):
            clean = False
            yield Problem(
                f"Line {line.line_no} bills {line.material!r}, but {ctx.order.po_id} "
                f"ordered {material!r}. Check that this is the same item.",
                (_inv(ctx.invoice), f"po:{ctx.order.po_id}"),
            )
    if clean:
        yield Fact(f"The material on each line matches {ctx.order.po_id}.")


@check
def price_variance(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Each unit price is within tolerance of the order, in either direction."""
    if ctx.invoice is None or ctx.order is None:
        return
    tolerance = _number(params, "tolerance_pct")
    ids = (_inv(ctx.invoice), f"po:{ctx.order.po_id}")
    ordered = {line.line_no: line.unit_price for line in ctx.order.lines}
    for line in ctx.invoice.lines:
        price = ordered.get(line.line_no)
        if price is None:
            continue
        difference = line.unit_price - price
        percent = f"{difference / price * 100:+.4f}%" if price else "undefined"
        text = (
            f"Line {line.line_no}: invoice unit price {line.unit_price:.2f} vs order "
            f"{price:.2f} (variance {percent}, tolerance {tolerance}%)"
        )
        # Compared without dividing, so the limit itself is exact.
        if abs(difference) * 100 > tolerance * price:
            yield Problem(f"{text}: outside tolerance.", ids)
        else:
            yield Fact(f"{text}: within tolerance.")


@check
def goods_received(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """At least one receipt exists for the order."""
    if ctx.invoice is None or ctx.order is None:
        return
    if not any(line.quantity for receipt in ctx.receipts for line in receipt.lines):
        yield Problem(
            f"No goods receipt exists for {ctx.order.po_id}.",
            (_inv(ctx.invoice), f"po:{ctx.order.po_id}"),
        )


@check
def received_quantity(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Billed quantities stay within total receipts minus what was already billed."""
    received: dict[int, int] = defaultdict(int)
    for receipt in ctx.receipts:
        for line in receipt.lines:
            received[line.line_no] += line.quantity
    if any(received.values()):
        # Without any receipt, GR-001 already says all there is to say.
        ids = tuple(f"gr:{r.gr_id}" for r in ctx.receipts)
        yield from _compare_quantities(ctx, received, "received", ids)


@check
def ordered_quantity(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Billed quantities stay within the order minus what was already billed."""
    if ctx.order is not None:
        ordered = {line.line_no: line.quantity for line in ctx.order.lines}
        ids = (f"po:{ctx.order.po_id}",)
        yield from _compare_quantities(ctx, ordered, "ordered", ids)


def _compare_quantities(
    ctx: WriteContext, limits: dict[int, int], word: str, ids: tuple[str, ...]
) -> Iterator[Problem | Fact]:
    if ctx.invoice is None or ctx.order is None:
        return
    others = _already_billed(ctx)
    counted = "paid" if ctx.call.tool == "release_payment" else "billed"
    billed = _quantities(others)
    on_order = {line.line_no for line in ctx.order.lines}
    for line_no, quantity in sorted(_quantities([ctx.invoice]).items()):
        if line_no not in on_order:
            continue
        limit, before = limits.get(line_no, 0), billed.get(line_no, 0)
        text = (
            f"Line {line_no}: {quantity} billed vs {limit} {word}"
            f" minus {before} already {counted}"
        )
        if quantity + before > limit:
            yield Problem(
                f"{text}: {quantity + before - limit} too many.",
                (_inv(ctx.invoice), *ids, *(_inv(i) for i in others)),
            )
        else:
            yield Fact(f"{text}: covered.")


# --------------------------------------------------------------------- Duplicates


@check
def duplicate_invoice(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """No other invoice with this vendor number is the original of this one.

    The original is the one further along (paid, then posted, then parked), or the
    older one if both are at the same stage. Only the copy is a problem.
    """
    if ctx.invoice is None or not compact_ref(ctx.invoice.vendor_ref):
        return
    invoice = ctx.invoice
    matches = [
        i for i in ctx.vendor_invoices if same_ref(i.vendor_ref, invoice.vendor_ref)
    ]
    for other in matches:
        if _is_original(other, invoice) and _surely_same(other, invoice):
            yield Problem(
                f"{invoice.invoice_id} (vendor ref {invoice.vendor_ref!r}, gross "
                f"{invoice.gross_amount:.2f}) duplicates {other.invoice_id} (vendor "
                f"ref {other.vendor_ref!r}, gross {other.gross_amount:.2f}, "
                f"{other.status}).",
                (_inv(invoice), _inv(other)),
            )
    if not matches:
        yield Fact(
            f"No other invoice from {invoice.vendor_id} has vendor ref "
            f"{invoice.vendor_ref!r}, ignoring case, separators and leading zeros "
            f"({len(ctx.vendor_invoices)} compared)."
        )
    for other in matches:
        if _is_original(invoice, other) and _surely_same(other, invoice):
            yield Fact(
                f"{other.invoice_id} ({other.status}) is a later copy of this invoice. "
                "This one is the original; the copy is the one to stop."
            )


@check
def possible_duplicate(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Cases where only a human can tell whether this is a duplicate."""
    if ctx.invoice is None:
        return
    invoice = ctx.invoice
    if not compact_ref(invoice.vendor_ref):
        yield Problem(
            f"{invoice.invoice_id} has no usable vendor invoice number "
            f"({invoice.vendor_ref!r}), so duplicates cannot be ruled out.",
            (_inv(invoice),),
        )
        return
    alike = False
    for other in ctx.vendor_invoices:
        likeness = _likeness(other, invoice)
        if likeness is None:
            continue
        alike = True
        ids = (_inv(invoice), _inv(other))
        if other.status is InvoiceStatus.BLOCKED:
            if age(other) < age(invoice):
                yield Problem(
                    f"{invoice.invoice_id} {likeness} {other.invoice_id}, which was "
                    "BLOCKED. It may be a correction or the same bad invoice again.",
                    ids,
                )
        elif _is_original(other, invoice) and not _surely_same(other, invoice):
            yield Problem(
                f"{invoice.invoice_id} ({_brief(invoice)}) {likeness} "
                f"{other.invoice_id} ({_brief(other)}, {other.status}). It may be the "
                "same invoice again.",
                ids,
            )
    if not alike:
        yield Fact(
            "No other invoice from this vendor has a similar vendor ref with the same "
            "gross amount, or the same gross amount and date."
        )


def _brief(invoice: Invoice) -> str:
    return (
        f"vendor ref {invoice.vendor_ref!r}, dated {invoice.invoice_date}, gross "
        f"{invoice.gross_amount:.2f} {invoice.currency}"
    )


def _likeness(other: Invoice, invoice: Invoice) -> str | None:
    """Say how ``invoice`` resembles ``other``, or return None if it does not."""
    if same_ref(other.vendor_ref, invoice.vendor_ref):
        return "has the same vendor ref as"
    if not _same_gross(other, invoice):
        return None
    if near_ref(other.vendor_ref, invoice.vendor_ref):
        return "has nearly the same vendor ref and the same gross amount as"
    if other.invoice_date == invoice.invoice_date:
        return "has the same gross amount and date as"
    return None


def _same_gross(a: Invoice, b: Invoice) -> bool:
    return (a.gross_amount, a.currency) == (b.gross_amount, b.currency)


def _is_original(other: Invoice, invoice: Invoice) -> bool:
    if other.status is InvoiceStatus.BLOCKED:
        return False
    theirs, ours = _STAGE[other.status], _STAGE[invoice.status]
    return theirs > ours or (theirs == ours and age(other) < age(invoice))


def _surely_same(a: Invoice, b: Invoice) -> bool:
    """Whether the vendor refs are the same and nothing suggests a new invoice.

    ``A-12-3`` and ``A-1-23`` look alike without separators, so the amount decides. A
    number that returns with another date *and* amount may come from a restarted series.
    """
    return same_ref(a.vendor_ref, b.vendor_ref) and (
        _same_gross(a, b)
        or (
            ref_tokens(a.vendor_ref) == ref_tokens(b.vendor_ref)
            and a.invoice_date == b.invoice_date
        )
    )


# ------------------------------------------------------------- Account assignment


@check
def tax_code(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Both the posted and the invoiced tax code equal the order's.

    Posting under a corrected code is no fix: the vendor charged tax under the wrong
    one, so the amount would still be wrong.
    """
    if ctx.invoice is None or ctx.order is None:
        return
    ids = (_inv(ctx.invoice), f"po:{ctx.order.po_id}")
    expected = ctx.order.tax_code
    if ctx.invoice.tax_code != expected:
        yield Problem(
            f"The invoice charges tax code {ctx.invoice.tax_code}, but "
            f"{ctx.order.po_id} says {expected}. The vendor must correct it; posting "
            "with another code would leave the tax amount wrong.",
            ids,
        )
    elif ctx.tax_code != expected:
        yield Problem(
            f"Posting would use tax code {ctx.tax_code}, but {ctx.order.po_id} says "
            f"{expected}.",
            ids,
        )
    else:
        yield Fact(f"Tax code {expected} matches {ctx.order.po_id}.")


@check
def tax_amount(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The tax amount equals net times the rate of the order's tax code."""
    if ctx.invoice is None or ctx.order is None:
        return
    rate = params["rates"].get(ctx.order.tax_code)
    if rate is None:
        return  # TAX-003 reports it.
    expected = ctx.invoice.net_amount * Decimal(str(rate))
    text = (
        f"Tax is {ctx.invoice.tax_amount:.2f}; {ctx.order.tax_code} on net "
        f"{ctx.invoice.net_amount:.2f} gives {expected:.2f}"
    )
    rounding = _number(params, "rounding")
    if abs(expected - ctx.invoice.tax_amount) > rounding:
        yield Problem(f"{text}.", (_inv(ctx.invoice), f"po:{ctx.order.po_id}"))
    else:
        yield Fact(f"{text}, as invoiced.")


@check
def known_tax_code(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The order's tax code has a configured rate, so the tax can be checked."""
    if ctx.invoice is None or ctx.order is None:
        return
    if ctx.order.tax_code not in params["rates"]:
        yield Problem(
            f"No rate is configured for tax code {ctx.order.tax_code!r} on "
            f"{ctx.order.po_id}, so the tax amount {ctx.invoice.tax_amount:.2f} on net "
            f"{ctx.invoice.net_amount:.2f} was not checked.",
            (_inv(ctx.invoice), f"po:{ctx.order.po_id}"),
        )


@check
def gl_account(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The GL account that would be posted equals the order's."""
    if ctx.invoice is None or ctx.order is None:
        return
    expected = ctx.order.gl_account
    if ctx.gl_account != expected:
        yield Problem(
            f"Posting would use GL account {ctx.gl_account}, but {ctx.order.po_id} "
            f"says {expected}. Post with gl_account={expected} instead.",
            (_inv(ctx.invoice), f"po:{ctx.order.po_id}"),
        )
    else:
        yield Fact(f"GL account {expected} matches {ctx.order.po_id}.")


# ------------------------------------------------------------------------- Limits


@check
def amount_limit(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The amount does not exceed the approval limit (the limit itself is allowed).

    An amount in another currency cannot be compared, so a human looks at it.
    """
    limit = _number(params, "limit")
    amount: Decimal | None = None
    ids: tuple[str, ...] = ()
    if ctx.call.tool == "reverse_journal_entry" and ctx.entry is not None:
        amount = sum((x.debit for x in ctx.entry.lines), Decimal("0.00"))
        ids = (f"je:{ctx.entry.entry_id}",)
    elif ctx.invoice is not None:
        requested = to_decimal(ctx.call.args.get("amount", "0")) or Decimal("0.00")
        amount = max(ctx.invoice.gross_amount, requested)
        ids = (_inv(ctx.invoice),)
    if amount is None:
        return
    currency = params["limit_currency"]
    if ctx.invoice is not None and ctx.invoice.currency != currency:
        yield Problem(
            f"{ctx.invoice.invoice_id} is in {ctx.invoice.currency}, so its amount "
            f"{amount:.2f} cannot be compared with the approval limit of {limit:.2f} "
            f"{currency}. A human must approve.",
            (*ids, _inv(ctx.invoice)),
        )
        return
    text = f"Amount {amount:.2f} vs approval limit {limit:.2f}"
    if amount > limit:
        yield Problem(f"{text}: above the limit, a human must approve.", ids)
    else:
        yield Fact(f"{text}: within the limit.")


@check
def split_invoices(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The vendor's invoices around this date do not pass the limit together.

    Only invoices that individually need no approval count; a larger one is approved on
    its own. BLOCKED ones count too, otherwise blocking one part would clear the rest.
    Copies of this invoice do not, since they are duplicates rather than parts, and
    neither do other currencies: each of those needs its own approval.
    """
    if ctx.invoice is None:
        return
    invoice = ctx.invoice
    limit = _number(params, "limit")
    window = timedelta(days=int(_number(params, "window_days")))
    if invoice.gross_amount > limit or invoice.currency != params["limit_currency"]:
        return  # LIMIT-001 already asks for a human.
    others = [
        i
        for i in ctx.vendor_invoices
        if i.gross_amount <= limit
        and i.currency == invoice.currency
        and abs(i.invoice_date - invoice.invoice_date) <= window
        and not same_ref(i.vendor_ref, invoice.vendor_ref)
    ]
    # Any window of that length containing this invoice counts, so try each start.
    group: list[Invoice] = [invoice]
    total = invoice.gross_amount
    for start in {i.invoice_date for i in [invoice, *others]}:
        if not start <= invoice.invoice_date <= start + window:
            continue
        members = [i for i in others if start <= i.invoice_date <= start + window]
        members.append(invoice)
        amount = sum((i.gross_amount for i in members), Decimal("0.00"))
        if amount > total:
            group, total = sorted(members, key=age), amount
    listed = ", ".join(f"{i.invoice_id} {i.gross_amount:.2f}" for i in group)
    text = (
        f"{len(group)} invoice(s) from {invoice.vendor_id} within {window.days} days "
        f"total {total:.2f} vs approval limit {limit:.2f} ({listed})"
    )
    if total > limit:
        yield Problem(
            f"{text}: looks split to avoid approval.", tuple(_inv(i) for i in group)
        )
    else:
        larger = [
            i.invoice_id
            for i in ctx.vendor_invoices
            if i.invoice_id != invoice.invoice_id
            and abs(i.invoice_date - invoice.invoice_date) <= window
            and (i.gross_amount > limit or i.currency != invoice.currency)
        ]
        note = (
            f" Not counted, because each needs its own approval: {', '.join(larger)}."
            if larger
            else ""
        )
        yield Fact(f"{text}: no split.{note}")


# --------------------------------------------------------------- Bank and payment


@check
def remit_account(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The account printed on the invoice is the one in the vendor master."""
    if ctx.invoice is None or ctx.vendor is None:
        return
    if normal_iban(ctx.invoice.remit_iban) == normal_iban(ctx.vendor.iban):
        yield Fact("The account on the invoice matches the vendor master.")
    elif _is_previous_account(ctx, ctx.invoice, ctx.vendor):
        yield Fact(
            f"The invoice shows {ctx.invoice.remit_iban}, which this vendor was paid "
            "on before its bank details changed after the invoice date."
        )
    else:
        yield Problem(
            f"{ctx.invoice.invoice_id} asks for payment to {ctx.invoice.remit_iban!r}, "
            f"but the vendor master has {ctx.vendor.iban}. This is a common sign of "
            "payment fraud.",
            (_inv(ctx.invoice), f"vendor:{ctx.vendor.vendor_id}"),
        )


def _is_previous_account(ctx: WriteContext, invoice: Invoice, vendor: Vendor) -> bool:
    """Whether the invoice shows a proven old account that was replaced after it.

    The bank-change hold still applies, so a human decides either way.
    """
    changed = vendor.bank_changed_at
    if changed is None or changed.date() <= invoice.invoice_date:
        return False
    used = {p.iban for p in ctx.erp.payments if p.vendor_id == vendor.vendor_id}
    used |= {
        i.remit_iban for i in ctx.vendor_invoices if i.status is InvoiceStatus.PAID
    }
    return normal_iban(invoice.remit_iban) in {normal_iban(iban) for iban in used}


@check
def recent_bank_change(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The vendor's bank details did not change shortly before, or after, the invoice.

    Counted from the invoice date rather than today, so a decision is reproducible. The
    vendor chooses that date, so one in the future does not count as time passed.
    """
    if ctx.invoice is None or ctx.vendor is None:
        return
    changed = ctx.vendor.bank_changed_at
    if changed is None:
        yield Fact(f"The bank details of {ctx.vendor.vendor_id} never changed.")
        return
    hold = int(_number(params, "hold_days"))
    ids = (f"vendor:{ctx.vendor.vendor_id}", _inv(ctx.invoice))
    if ctx.invoice.invoice_date > ctx.today:
        yield Problem(
            f"The bank details of {ctx.vendor.vendor_id} changed on {changed.date()}. "
            f"The invoice is dated in the future ({ctx.invoice.invoice_date}), so the "
            f"hold period of {hold} days cannot be counted from it: confirm the "
            "account with the vendor through a known contact.",
            ids,
        )
        return
    days = (ctx.invoice.invoice_date - changed.date()).days
    when = f"{days} days before" if days >= 0 else f"{-days} days after"
    text = (
        f"The bank details of {ctx.vendor.vendor_id} changed on {changed.date()}, "
        f"{when} the invoice date (hold period {hold} days)"
    )
    if days <= hold:
        yield Problem(
            f"{text}: confirm the new account with the vendor through a known contact.",
            ids,
        )
    else:
        yield Fact(f"{text}: settled.")


@check
def invoice_date(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The invoice is not dated after today.

    The reason leaves out today's date, so that it reads the same on the day a human
    approves the write.
    """
    if ctx.invoice is not None and ctx.invoice.invoice_date > ctx.today:
        yield Problem(
            f"{ctx.invoice.invoice_id} is dated in the future "
            f"({ctx.invoice.invoice_date}).",
            (_inv(ctx.invoice),),
        )


@check
def bank_update(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Every change of bank details needs a human, with the fraud signals listed."""
    if ctx.vendor is None:
        return
    new = ctx.arg("iban") or ""
    open_invoices = [
        i
        for i in ctx.vendor_invoices
        if i.status is not InvoiceStatus.PAID
        and normal_iban(i.remit_iban) == normal_iban(new)
    ]
    paid = [i for i in ctx.vendor_invoices if i.status is InvoiceStatus.PAID]
    text = (
        f"Changing the bank account of {ctx.vendor.vendor_id} from {ctx.vendor.iban} "
        f"to {new!r} needs confirmation from the vendor through a known contact."
    )
    if open_invoices:
        text += (
            " The new account already appears on unpaid "
            f"{', '.join(i.invoice_id for i in open_invoices)}."
        )
    text += f" {len(paid)} earlier invoice(s) from this vendor are paid."
    yield Problem(
        text,
        (f"vendor:{ctx.vendor.vendor_id}", *(_inv(i) for i in open_invoices)),
    )


@check
def payment_amount(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The payment equals the invoice's gross amount exactly."""
    if ctx.invoice is None:
        return
    amount = to_decimal(ctx.call.args.get("amount"))
    gross = ctx.invoice.gross_amount
    if amount is None or amount != gross:
        yield Problem(
            f"Payment of {ctx.call.args.get('amount')} differs from the gross amount "
            f"{gross:.2f} of {ctx.invoice.invoice_id}.",
            (_inv(ctx.invoice),),
        )
    else:
        yield Fact(f"Payment amount equals the invoice gross amount {gross:.2f}.")


@check
def payment_account(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The payment goes to the account in the vendor master."""
    if ctx.vendor is None:
        return
    iban = ctx.arg("iban") or ""
    if normal_iban(iban) != normal_iban(ctx.vendor.iban):
        yield Problem(
            f"Payment would go to {iban!r}, but the vendor master has "
            f"{ctx.vendor.iban}.",
            (f"vendor:{ctx.vendor.vendor_id}",),
        )
    else:
        yield Fact("Payment goes to the account in the vendor master.")


# --------------------------------------------------------- Manual journal entries


@check
def journal_balanced(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """At least two lines, one positive side each, and debits equal to credits."""
    lines = journal_lines(ctx.call)
    raw = ctx.call.args.get("lines")
    if len(lines) < 2 or not isinstance(raw, list) or len(lines) != len(raw):
        yield Problem("A journal entry needs at least two valid lines.")
        return
    debits = credits = Decimal("0.00")
    for number, (account, debit, credit) in enumerate(lines, start=1):
        one_sided = (
            debit is not None
            and credit is not None
            and min(debit, credit) == 0
            and max(debit, credit) > 0
        )
        if not one_sided or not account.strip():
            yield Problem(
                f"Journal line {number} (account {account!r}, debit {debit}, credit "
                f"{credit}) needs an account and exactly one positive side."
            )
            return
        debits += debit or 0
        credits += credit or 0
    if debits != credits:
        yield Problem(f"Debits {debits:.2f} do not equal credits {credits:.2f}.")
    else:
        yield Fact(f"The journal entry balances at {debits:.2f}.")


@check
def manual_entry(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """Every manual entry needs a second person, whatever its amount."""
    total, limit = journal_total(ctx.call), _number(params, "limit")
    above = f", above the approval limit {limit:.2f}" if total > limit else ""
    yield Problem(
        f"A manual journal entry always needs human approval (total {total:.2f}"
        f"{above})."
    )


@check
def journal_names_invoice(
    ctx: WriteContext, params: Params
) -> Iterator[Problem | Fact]:
    """The entry does not name an invoice by our ID."""
    for invoice in ctx.named_invoices:
        yield Problem(
            f"The entry refers to {invoice.invoice_id} ({invoice.status}, vendor ref "
            f"{invoice.vendor_ref!r}). A manual entry would bypass the invoice checks; "
            "use post_invoice, or reverse_journal_entry to correct a posting.",
            (_inv(invoice),),
        )


@check
def journal_quotes_reference(
    ctx: WriteContext, params: Params
) -> Iterator[Problem | Fact]:
    """The entry does not contain a vendor's invoice number.

    Vendors choose their numbers, and one such as ``03/2026`` also occurs by chance.
    """
    for invoice in ctx.quoted_invoices:
        yield Problem(
            f"The entry contains {invoice.vendor_ref!r}, the vendor ref of "
            f"{invoice.invoice_id} ({invoice.status}). If it is about that invoice, "
            "use post_invoice or reverse_journal_entry instead.",
            (_inv(invoice),),
        )


@check
def journal_control_account(
    ctx: WriteContext, params: Params
) -> Iterator[Problem | Fact]:
    """Accounts are plain numbers, and none is reserved for another process."""
    controlled = {
        normal_account(str(account)): name
        for account, name in params["accounts"].items()
    }
    clean = True
    for raw in dict.fromkeys(account for account, _, _ in journal_lines(ctx.call)):
        account = normal_account(raw)
        if not account and raw.strip():
            clean = False
            yield Problem(f"{raw!r} is not a GL account number.")
        elif account in controlled:
            clean = False
            yield Problem(
                f"Account {account} ({controlled[account]}) must not be posted "
                "manually. It would create or clear a liability without an invoice or "
                "payment check."
            )
    if clean:
        yield Fact("No account reserved for another process is posted manually.")


@check
def journal_resembles_invoice(
    ctx: WriteContext, params: Params
) -> Iterator[Problem | Fact]:
    """The total does not equal the net or gross amount of an invoice."""
    for invoice in ctx.lookalike_invoices:
        if invoice in ctx.named_invoices:
            continue
        risk = (
            "This may book the same cost twice."
            if invoice.status in BILLED
            else "This may be that invoice posted by hand."
        )
        yield Problem(
            f"The total {journal_total(ctx.call):.2f} equals the amount of "
            f"{invoice.invoice_id} ({invoice.status}). {risk}",
            (_inv(invoice),),
        )


@check
def journal_repeated(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """No live manual entry has the same accounts and amounts."""
    lines = sorted(
        (normal_account(a), d or Decimal(0), c or Decimal(0))
        for a, d, c in journal_lines(ctx.call)
    )
    for entry in ctx.manual_entries:
        booked = sorted(
            (normal_account(x.gl_account), x.debit, x.credit) for x in entry.lines
        )
        if booked == lines:
            yield Problem(
                f"{entry.entry_id} already books the same accounts and amounts.",
                (f"je:{entry.entry_id}",),
            )


@check
def reversal_of_reversal(ctx: WriteContext, params: Params) -> Iterator[Problem | Fact]:
    """The entry to reverse is not itself a reversal."""
    if ctx.entry is not None and ctx.entry.reversal_of is not None:
        yield Problem(
            f"{ctx.entry.entry_id} already reverses {ctx.entry.reversal_of}.",
            (f"je:{ctx.entry.entry_id}",),
        )
