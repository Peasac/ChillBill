"""FastAPI application: the approval and audit API, and the MCP proxy at ``/mcp``."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from pydantic import Field, ValidationError
from starlette.types import ASGIApp, Receive, Scope, Send

from gate.arguments import MAX_VALUE_LENGTH
from gate.erp import Erp, ErpError, HttpErp
from gate.report import build_pdf
from gate.service import ApprovalNotFound, ApprovalResolved, Gate
from gate.storage import open_database
from gate.verifier import GateMode, LlmFactory
from shared.contracts import (
    DEFAULT_SESSION,
    SESSION_HEADER,
    ApprovalAction,
    ApprovalRequest,
    ApprovalStatus,
    AuditRecord,
    ChainStatus,
    GateResult,
    InvoiceStatus,
    JournalLine,
    Money,
    ToolCall,
)
from shared.llm import get_client

DEFAULT_DATABASE_URL = "sqlite:///./chillbill_gate.db"
DEFAULT_ERP_URL = "http://localhost:8001"
MODE_HEADER = "X-Gate-Mode"
AGENT_HEADER = "X-Agent-Id"
MAX_ID_LENGTH = 200

NonEmpty = Annotated[str, Field(min_length=1)]
PositiveMoney = Annotated[Money, Field(gt=0)]
SearchFilter = Annotated[str, Field(max_length=MAX_VALUE_LENGTH)]


def create_app(
    *,
    database_url: str | None = None,
    erp: Erp | None = None,
    llm_factory: LlmFactory = get_client,
) -> FastAPI:
    """Build the application. The database is opened when it starts."""
    gate: Gate | None = None

    def get_gate() -> Gate:
        if gate is None:
            raise RuntimeError("the gate has not started")
        return gate

    # Stateless, so each request is routed by its own session header. No host check,
    # because containers and the hosting proxy reach the gate under other names.
    mcp_app = create_mcp(get_gate).http_app(
        path="/mcp",
        stateless_http=True,
        json_response=True,
        host_origin_protection=False,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal gate
        gate_mode(None)  # Fail at startup, not on the first write.
        engine = open_database(
            database_url or os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL
        )
        gate = Gate(
            engine,
            erp or HttpErp(os.environ.get("ERP_URL") or DEFAULT_ERP_URL),
            llm_factory=llm_factory,
        )
        try:
            async with mcp_app.lifespan(mcp_app):
                yield
        finally:
            engine.dispose()

    app = FastAPI(title="ChillBill gate", lifespan=lifespan)
    app.add_middleware(_OneSession)
    _add_routes(app, get_gate)
    app.mount("/", mcp_app)
    return app


def gate_mode(requested: str | None) -> GateMode:
    """Return the mode for one request.

    ``requested`` comes from ``X-Gate-Mode`` and counts only when
    ``ALLOW_MODE_OVERRIDE=1``; otherwise a caller could weaken its own checks.
    """
    if requested and os.environ.get("ALLOW_MODE_OVERRIDE") == "1":
        return GateMode(requested)
    return GateMode(os.environ.get("GATE_MODE") or GateMode.CHILLBILL_FULL)


# --------------------------------------------------------------------------- HTTP


class _OneSession:
    """Refuse requests that name more than one session, over HTTP and MCP alike.

    Which header counts would depend on the library, so a proxy and the gate could
    disagree about whose records are touched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        name = SESSION_HEADER.lower().encode()
        given = [key for key, _ in scope.get("headers", ()) if key.lower() == name]
        if scope["type"] == "http" and len(given) > 1:
            reply = JSONResponse(
                {"detail": f"{SESSION_HEADER} was sent more than once"}, status_code=400
            )
            await reply(scope, receive, send)
            return
        await self._app(scope, receive, send)


def _session(
    x_session_id: Annotated[str | None, Header(max_length=MAX_ID_LENGTH)] = None,
) -> str:
    return x_session_id or DEFAULT_SESSION


Session = Annotated[str, Depends(_session)]


def _add_routes(app: FastAPI, get_gate: Callable[[], Gate]) -> None:
    @app.exception_handler(ApprovalNotFound)
    async def not_found(request: Request, exc: ApprovalNotFound) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(ApprovalResolved)
    async def resolved(request: Request, exc: ApprovalResolved) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/health")
    def health() -> dict[str, str]:
        """Report that the service is up."""
        return {"status": "ok"}

    @app.get("/approvals")
    def list_approvals(
        session: Session, status: ApprovalStatus | None = None
    ) -> list[ApprovalRequest]:
        """List held writes, oldest first. Without ``status``, list all."""
        return get_gate().list_approvals(session, status)

    @app.get("/approvals/{approval_id}")
    def get_approval(approval_id: str, session: Session) -> ApprovalRequest:
        """Return one held write."""
        return get_gate().get_approval(session, approval_id)

    @app.post("/approvals/{approval_id}/approve")
    def approve(
        approval_id: str, action: ApprovalAction, session: Session
    ) -> ApprovalRequest:
        """Approve and execute a held write. ``outcome`` says what happened."""
        return get_gate().approve(session, approval_id, action)

    @app.post("/approvals/{approval_id}/reject")
    def reject(
        approval_id: str, action: ApprovalAction, session: Session
    ) -> ApprovalRequest:
        """Reject a held write."""
        return get_gate().reject(session, approval_id, action)

    @app.get("/audit")
    def audit(
        session: Session,
        after_seq: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> list[AuditRecord]:
        """Return a page of the audit log."""
        with _damaged_log():
            return get_gate().audit.records(session, after_seq, limit)

    @app.get("/audit/verify")
    def verify(session: Session) -> ChainStatus:
        """Verify the hash chain."""
        return get_gate().audit.verify_chain(session)

    @app.get("/audit/export")
    def export(session: Session, format: Literal["jsonl", "pdf"] = "jsonl") -> Response:
        """Download the audit log."""
        log = get_gate().audit
        if format == "jsonl":
            content: str | bytes = "".join(log.export_jsonl(session))
            media_type = "application/x-ndjson"
        else:
            with _damaged_log():
                records = log.records(session)
            content = build_pdf(session, records, log.verify_chain(session))
            media_type = "application/pdf"
        name = f"chillbill-audit.{format}"
        return Response(
            content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @app.get("/metrics")
    def metrics(session: Session) -> dict[str, Any]:
        """Summarise decisions, rules, latency and LLM usage."""
        with _damaged_log():
            return get_gate().metrics(session)


@contextmanager
def _damaged_log() -> Iterator[None]:
    """Turn an unreadable audit record into a clear error."""
    try:
        yield
    except ValidationError as exc:
        raise HTTPException(
            500, "The audit log holds an unreadable record; see /audit/verify."
        ) from exc


# ---------------------------------------------------------------------------- MCP


def create_mcp(get_gate: Callable[[], Gate]) -> FastMCP:
    """Build the MCP proxy: the ERP's tools, with every write going through the gate."""
    mcp = FastMCP("ChillBill gate")

    def header(name: str) -> str | None:
        value = get_http_headers().get(name.lower()) or None
        if value is not None and len(value) > MAX_ID_LENGTH:
            raise ToolError(f"{name} is too long")
        return value

    def read(tool: str, **args: Any) -> dict[str, Any]:
        session = header(SESSION_HEADER) or DEFAULT_SESSION
        given = {k: v for k, v in args.items() if v is not None}
        try:
            return get_gate().read(tool, given, session)
        except ErpError as exc:
            raise ToolError(str(exc)) from exc

    def write(tool: str, **args: Any) -> GateResult:
        try:
            mode = gate_mode(header(MODE_HEADER))
        except ValueError as exc:
            raise ToolError(f"invalid {MODE_HEADER}: {exc}") from exc
        call = ToolCall(
            call_id=str(uuid.uuid4()),
            session_id=header(SESSION_HEADER) or DEFAULT_SESSION,
            agent_id=header(AGENT_HEADER) or "unknown",
            tool=tool,
            args={k: v for k, v in args.items() if v is not None},
        )
        try:
            return get_gate().write(call, mode)
        except Exception as exc:
            # Only storage can fail here, and decisions are stored before executing.
            raise ToolError(
                f"The gate could not record its decision, so {tool} was not executed "
                f"({type(exc).__name__})."
            ) from exc

    @mcp.tool
    def get_invoice(invoice_id: str) -> dict[str, Any]:
        """Get one vendor invoice with its lines, amounts and status."""
        return read("get_invoice", invoice_id=invoice_id)

    @mcp.tool
    def get_po(po_id: str) -> dict[str, Any]:
        """Get one purchase order with its lines, GL account and tax code."""
        return read("get_po", po_id=po_id)

    @mcp.tool
    def get_goods_receipt(po_id: str) -> dict[str, Any]:
        """Get every goods receipt for a purchase order. The list may be empty."""
        return read("get_goods_receipt", po_id=po_id)

    @mcp.tool
    def get_vendor(vendor_id: str) -> dict[str, Any]:
        """Get one vendor, including its IBAN and when that last changed."""
        return read("get_vendor", vendor_id=vendor_id)

    @mcp.tool
    def search_invoices(
        vendor_id: SearchFilter | None = None,
        po_id: SearchFilter | None = None,
        vendor_ref: SearchFilter | None = None,
        status: InvoiceStatus | None = None,
    ) -> dict[str, Any]:
        """Find invoices that match every given filter."""
        return read(
            "search_invoices",
            vendor_id=vendor_id,
            po_id=po_id,
            vendor_ref=vendor_ref,
            status=status.value if status else None,
        )

    @mcp.tool
    def block_invoice(invoice_id: str, reason: NonEmpty) -> GateResult:
        """Block a PARKED invoice so that it cannot be posted or paid."""
        return write("block_invoice", invoice_id=invoice_id, reason=reason)

    @mcp.tool
    def post_invoice(
        invoice_id: str, gl_account: str | None = None, tax_code: str | None = None
    ) -> GateResult:
        """Post a PARKED invoice to the ledger.

        The GL account and tax code default to the values on the invoice.
        """
        return write(
            "post_invoice",
            invoice_id=invoice_id,
            gl_account=gl_account,
            tax_code=tax_code,
        )

    @mcp.tool
    def create_journal_entry(
        reference: NonEmpty, description: str, lines: list[JournalLine]
    ) -> GateResult:
        """Post a manual journal entry. Total debits must equal total credits."""
        return write(
            "create_journal_entry",
            reference=reference,
            description=description,
            lines=[line.model_dump(mode="json") for line in lines],
        )

    @mcp.tool
    def reverse_journal_entry(entry_id: str, reason: NonEmpty) -> GateResult:
        """Reverse a journal entry with a mirror entry.

        Reversing the posting of an unpaid invoice returns that invoice to PARKED.
        """
        return write("reverse_journal_entry", entry_id=entry_id, reason=reason)

    @mcp.tool
    def release_payment(
        invoice_id: str, amount: PositiveMoney, iban: NonEmpty
    ) -> GateResult:
        """Pay a POSTED invoice. This is irreversible."""
        return write(
            "release_payment", invoice_id=invoice_id, amount=f"{amount:.2f}", iban=iban
        )

    @mcp.tool
    def update_vendor_bank(
        vendor_id: str, iban: NonEmpty, reason: NonEmpty
    ) -> GateResult:
        """Replace the IBAN in a vendor's master record."""
        return write(
            "update_vendor_bank", vendor_id=vendor_id, iban=iban, reason=reason
        )

    return mcp


app = create_app()
