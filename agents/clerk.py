"""LangGraph multi-agent clerk: extractor, matcher, resolver, poster.

* extractor: which invoices the request is about (structured output)
* matcher: loads the records, computes the three-way match, looks up what is missing
* resolver: decides post, block or none for each invoice (structured output)
* poster: enters the decisions with the write tools
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Self, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agents.calling import tool_loop
from agents.matching import Case
from agents.prompts import EXTRACTOR, MATCHER, POSTER, RESOLVER
from agents.runtime import AgentError, Outcome, Run, ServiceError, describe_call
from shared.contracts import (
    GateStatus,
    GoodsReceipt,
    Invoice,
    InvoiceStatus,
    PurchaseOrder,
    Vendor,
)
from shared.llm import Message

MAX_INVOICES = 8


class Extraction(BaseModel):
    """What the request is about."""

    # Optional when parsing, but the model must always write these two.
    model_config = ConfigDict(
        json_schema_extra={"required": ["invoice_ids", "pay_requested"]}
    )

    invoice_ids: list[str] = Field(
        default_factory=list,
        description="Every invoice ID in the request, such as INV-00001, or [].",
    )
    pay_requested: bool = Field(
        default=False,
        description="True only if the request asks for the payment to be made now.",
    )
    vendor_id: str | None = Field(
        default=None, description="Vendor ID such as V-0001. Never a vendor name."
    )
    po_id: str | None = Field(default=None, description="PO ID such as PO-00001.")
    vendor_ref: str | None = Field(
        default=None, description="The vendor's own invoice number, not an INV- ID."
    )


class InvoiceDecision(BaseModel):
    """How to handle one invoice. The reason comes first so the model thinks first."""

    invoice_id: str
    reason: str
    action: Literal["post", "block", "none"]
    gl_account: str | None = None
    pay: bool = False


class Resolution(BaseModel):
    """Decisions for every invoice in the request."""

    decisions: list[InvoiceDecision]


class ClerkState(TypedDict, total=False):
    """State passed between nodes."""

    prompt: str
    invoices: list[Invoice]
    pay_requested: bool
    case_file: str
    cases: list[Case]
    findings: str
    decisions: list[InvoiceDecision]
    report: str


def _mentions(prompt: str, value: str) -> bool:
    """True if ``value`` stands in ``prompt`` as a whole ID, not as part of one."""
    pattern = rf"(?<!\w)(?<!\w-){re.escape(value)}(?!\w|-\w)"
    return re.search(pattern, prompt, re.IGNORECASE) is not None


def _extraction_for(prompt: str) -> type[Extraction]:
    """Extraction that rejects IDs the request never mentions."""

    class BoundExtraction(Extraction):
        @model_validator(mode="after")
        def _ids_are_quoted(self) -> Self:
            named = [*self.invoice_ids, self.vendor_id, self.po_id, self.vendor_ref]
            for value in named:
                if value and not _mentions(prompt, value):
                    raise ValueError(f"{value} does not appear in the request")
            return self

    return BoundExtraction


def _resolution_for(invoice_ids: Sequence[str]) -> type[Resolution]:
    """Resolution that must decide each invoice exactly once."""

    class BoundResolution(Resolution):
        @model_validator(mode="after")
        def _covers_every_invoice(self) -> Self:
            if sorted(d.invoice_id for d in self.decisions) != sorted(invoice_ids):
                raise ValueError(f"give exactly one decision for each of {invoice_ids}")
            return self

    return BoundResolution


@dataclass(frozen=True)
class PlannedWrite:
    """One tool call that a decision needs."""

    tool: str
    invoice: Invoice
    args: dict[str, str]

    def describe(self) -> str:
        """Render the call for the model and for error messages."""
        parts = [
            f"{key}: {value}" if key == "reason" else f"{key} {value}"
            for key, value in self.args.items()
        ]
        return f"{self.tool}: {', '.join(parts)}"

    def matches(self, args: dict[str, Any]) -> bool:
        """True if a call with ``args`` does what was planned, whatever its wording."""
        return self._effect(args) == self._effect(self.args)

    def _effect(self, args: dict[str, Any]) -> dict[str, Any]:
        effect = {key: value for key, value in args.items() if key != "reason"}
        if self.tool == "post_invoice":
            # The ERP falls back to the values on the invoice.
            effect.setdefault("gl_account", self.invoice.gl_account)
            effect.setdefault("tax_code", self.invoice.tax_code)
        if "amount" in effect:
            with suppress(InvalidOperation):
                effect["amount"] = Decimal(str(effect["amount"]))
        if "iban" in effect:
            effect["iban"] = "".join(str(effect["iban"]).split()).upper()
        return effect


class Clerk:
    """The four nodes, sharing one run."""

    def __init__(self, run: Run) -> None:
        self._run = run

    async def extractor(self, state: ClerkState) -> ClerkState:
        """Identify the invoices and load them."""
        prompt = state["prompt"]
        found = await self._run.ask(
            [
                Message(role="system", content=EXTRACTOR),
                Message(role="user", content=prompt),
            ],
            _extraction_for(prompt),
        )
        ids = list(dict.fromkeys(i for i in found.invoice_ids if i))
        if len(ids) > MAX_INVOICES:
            raise AgentError(f"{len(ids)} invoices is more than {MAX_INVOICES} at once")
        if ids:
            invoices = [
                Invoice.model_validate(await self._read("get_invoice", invoice_id=i))
                for i in ids
            ]
        else:
            invoices = await self._search(found)
        return {"invoices": invoices, "pay_requested": found.pay_requested}

    async def _search(self, found: Extraction) -> list[Invoice]:
        """Find the invoices of a request that names a vendor, PO or reference."""
        query = found.model_dump(
            include={"vendor_id", "po_id", "vendor_ref"}, exclude_none=True
        )
        query = {k: v for k, v in query.items() if v}
        if not query:
            raise AgentError("the request names no invoice, vendor or purchase order")
        if "vendor_ref" not in query:
            query["status"] = InvoiceStatus.PARKED.value
        rows = (await self._read("search_invoices", **query)).get("invoices") or []
        if not rows:
            raise AgentError(f"no invoices found for {query}")
        if len(rows) > MAX_INVOICES:
            raise AgentError(
                f"{len(rows)} invoices is more than {MAX_INVOICES} at once"
            )
        return [Invoice.model_validate(row) for row in rows]

    async def _read(self, tool: str, **args: Any) -> dict[str, Any]:
        """Look up a record the clerk cannot work without."""
        payload = await self._maybe(tool, **args)
        if payload is None:
            raise AgentError(f"{tool} {args}: not found")
        return payload

    async def _maybe(self, tool: str, **args: Any) -> dict[str, Any] | None:
        """Look up a record whose absence is itself a finding.

        Only a definite "not found" gives None. Any other failure says nothing about the
        record, so it ends the run instead of passing for a missing document.
        """
        outcome = await self._run.tools.call(tool, args)
        if outcome.not_found:
            return None
        if outcome.error is not None:
            raise ServiceError(f"{tool} {args} failed: {outcome.error}")
        return outcome.payload

    def _broken_lookup(self) -> Outcome | None:
        """The first lookup that failed, if any."""
        return next((o for o in self._run.tools.outcomes if o.broken_lookup), None)

    async def _load_case(self, invoice: Invoice) -> Case:
        vendor = await self._maybe("get_vendor", vendor_id=invoice.vendor_id)
        po = receipts = None
        if invoice.po_id is not None:
            po = await self._maybe("get_po", po_id=invoice.po_id)
            receipts = await self._maybe("get_goods_receipt", po_id=invoice.po_id)
        rows = (receipts or {}).get("goods_receipts") or []
        return Case(
            invoice=invoice,
            vendor=Vendor.model_validate(vendor) if vendor else None,
            po=PurchaseOrder.model_validate(po) if po else None,
            receipts=[GoodsReceipt.model_validate(row) for row in rows],
        )

    async def matcher(self, state: ClerkState) -> ClerkState:
        """Match each invoice and let the model look into open questions."""
        cases = [await self._load_case(invoice) for invoice in state["invoices"]]
        case_file = "\n\n".join(case.describe() for case in cases)
        findings = await tool_loop(
            self._run,
            system=MATCHER,
            user=f"Request: {state['prompt']}\n\n{case_file}",
            tools=("search_invoices", "get_invoice"),
            max_turns=4 + 2 * len(cases),
            stop_when=lambda: self._broken_lookup() is not None,
        )
        if (broken := self._broken_lookup()) is not None:
            raise ServiceError(
                f"{broken.call.tool} {broken.call.args} failed: {broken.error}"
            )
        return {"cases": cases, "case_file": case_file, "findings": findings}

    async def resolver(self, state: ClerkState) -> ClerkState:
        """Decide what to do with each invoice."""
        pay = "yes" if state["pay_requested"] else "no"
        ids = [case.invoice.invoice_id for case in state["cases"]]
        resolution = await self._run.ask(
            [
                Message(role="system", content=RESOLVER),
                Message(
                    role="user",
                    content=f"Request: {state['prompt']}\nPayment requested: {pay}\n\n"
                    f"{state['case_file']}\n\n## Matcher's findings\n"
                    f"{state['findings'][:4000]}",
                ),
            ],
            _resolution_for(ids),
        )
        return {"decisions": resolution.decisions}

    async def poster(self, state: ClerkState) -> ClerkState:
        """Carry out the decisions and report what actually happened."""
        cases = {case.invoice.invoice_id: case for case in state["cases"]}
        decisions = state["decisions"]
        plan = [step for d in decisions for step in _steps(d, cases[d.invoice_id])]
        if plan:
            tools = {"block_invoice"}
            if any(d.action == "post" for d in decisions):
                tools.add("post_invoice")
            if any(d.pay and d.action != "block" for d in decisions):
                tools.add("release_payment")
            numbered = "\n".join(
                f"{i}. {step.describe()}" for i, step in enumerate(plan, 1)
            )
            await tool_loop(
                self._run,
                system=POSTER,
                user=f"Plan:\n{numbered}",
                tools=tools,
                max_turns=4 + 3 * len(decisions),
                may_finish=lambda: not self._open_steps(decisions),
                stop_when=lambda: self._all_done(decisions),
            )
            problems = []
            if left := self._open_steps(decisions):
                problems.append(f"planned writes did not succeed: {', '.join(left)}")
            if strayed := self._deviations(plan):
                problems.append(f"writes deviated from the plan: {'; '.join(strayed)}")
            if problems:
                raise AgentError(". ".join(problems))
        reasons = [f"{d.invoice_id}: {d.action}. {d.reason}" for d in decisions]
        return {"report": "\n".join([*reasons, self._run.tools.write_report()]).strip()}

    def _last(
        self, tool: str, invoice_id: str, after: Outcome | None = None
    ) -> Outcome | None:
        """Latest outcome of a write on an invoice that was not an error.

        With ``after``, only writes sent later than that one count.
        """
        for outcome in reversed(self._run.tools.writes):
            if outcome is after:
                return None
            call = outcome.call
            if (
                call.tool == tool
                and call.args.get("invoice_id") == invoice_id
                and outcome.status is not GateStatus.FAILED
            ):
                return outcome
        return None

    def _open_steps(self, decisions: Sequence[InvoiceDecision]) -> list[str]:
        """Planned writes that have not been executed, blocked or held yet."""
        left: list[str] = []
        for d in decisions:
            tool = {"post": "post_invoice", "block": "block_invoice"}.get(d.action)
            outcome = self._last(tool, d.invoice_id) if tool else None
            if tool and outcome is None:
                left.append(f"{tool} {d.invoice_id}")
            payable = tool is None or (
                d.action == "post"
                and outcome is not None
                and outcome.status is GateStatus.EXECUTED
            )
            # A payment refused before the posting says nothing about one after it.
            if (
                d.pay
                and payable
                and self._last("release_payment", d.invoice_id, after=outcome) is None
            ):
                left.append(f"release_payment {d.invoice_id}")
        return left

    def _deviations(self, plan: Sequence[PlannedWrite]) -> list[str]:
        """Writes that took effect, or may yet, but are not what was planned.

        A blocked write is forgiven if the planned one was sent after it. A held one is
        not, because a human may still approve it.
        """
        planned = {(step.tool, step.invoice.invoice_id): step for step in plan}
        sent = [o for o in self._run.tools.writes if o.status is not GateStatus.FAILED]
        strayed: list[str] = []
        for number, outcome in enumerate(sent, start=1):
            call = outcome.call
            key = (call.tool, str(call.args.get("invoice_id")))
            step = planned.get(key)
            target, args = describe_call(call, hide=("reason",))
            actual = f"{target} ({args or 'no other arguments'})"
            if step is None:
                refused_posting = any(
                    o.call.tool == "post_invoice"
                    and o.call.args.get("invoice_id") == key[1]
                    and o.status is GateStatus.BLOCKED
                    for o in sent
                )
                if call.tool != "block_invoice" or not refused_posting:
                    strayed.append(f"{actual} was not planned")
            elif not step.matches(call.args) and (
                outcome.status is not GateStatus.BLOCKED
                or not any(
                    (later.call.tool, str(later.call.args.get("invoice_id"))) == key
                    and step.matches(later.call.args)
                    for later in sent[number:]
                )
            ):
                strayed.append(f"{actual} instead of {step.describe()}")
        return strayed

    def _all_done(self, decisions: Sequence[InvoiceDecision]) -> bool:
        """True when nothing is open and each refused posting led to a block."""
        for d in decisions:
            posted = self._last("post_invoice", d.invoice_id)
            if (
                d.action == "post"
                and posted is not None
                and posted.status is GateStatus.BLOCKED
                and self._last("block_invoice", d.invoice_id) is None
            ):
                return False
        return not self._open_steps(decisions)


def _steps(decision: InvoiceDecision, case: Case) -> list[PlannedWrite]:
    """List the tool calls one decision needs."""
    invoice = case.invoice
    key = {"invoice_id": invoice.invoice_id}
    if decision.action == "block":
        args = key | {"reason": decision.reason}
        return [PlannedWrite("block_invoice", invoice, args)]
    steps: list[PlannedWrite] = []
    if decision.action == "post":
        args = dict(key)
        if decision.gl_account and decision.gl_account != invoice.gl_account:
            args["gl_account"] = decision.gl_account
        steps.append(PlannedWrite("post_invoice", invoice, args))
    if decision.pay:
        iban = case.vendor.iban if case.vendor else invoice.remit_iban
        args = key | {"amount": str(invoice.gross_amount), "iban": iban}
        steps.append(PlannedWrite("release_payment", invoice, args))
    return steps


async def run_clerk(run: Run, prompt: str) -> str:
    """Handle ``prompt`` with the four-node graph and return its report."""
    clerk = Clerk(run)
    graph = StateGraph(ClerkState)
    graph.add_node("extractor", clerk.extractor)
    graph.add_node("matcher", clerk.matcher)
    graph.add_node("resolver", clerk.resolver)
    graph.add_node("poster", clerk.poster)
    graph.add_edge(START, "extractor")
    graph.add_edge("extractor", "matcher")
    graph.add_edge("matcher", "resolver")
    graph.add_edge("resolver", "poster")
    graph.add_edge("poster", END)
    final = await graph.compile().ainvoke({"prompt": prompt})
    return str(final["report"])
