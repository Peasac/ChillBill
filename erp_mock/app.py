"""FastAPI application: REST, admin endpoints, health check and MCP at ``/mcp``."""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from erp_mock.errors import ErpError, InvalidInputError
from erp_mock.mcp_server import create_mcp
from erp_mock.schemas import (
    MAX_SESSION_ID_LENGTH,
    BlockInvoiceRequest,
    CreateJournalEntryRequest,
    GoodsReceiptList,
    InvoiceList,
    PostInvoiceRequest,
    ReleasePaymentRequest,
    ReverseJournalEntryRequest,
    UpdateVendorBankRequest,
)
from erp_mock.store import ErpStore
from shared.contracts import (
    DEFAULT_SESSION,
    SESSION_HEADER,
    ErpSnapshot,
    Invoice,
    InvoiceStatus,
    JournalEntry,
    Payment,
    PurchaseOrder,
    ResetRequest,
    Vendor,
)

logger = logging.getLogger(__name__)

_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "Not found"}}
_WRITE_ERRORS: dict[int | str, dict[str, Any]] = {
    **_NOT_FOUND,
    409: {"description": "Not allowed in the record's current state"},
}


class _StoreHolder:
    """Opens the store on first use, so importing the app needs no database."""

    def __init__(self, database_url: str | None) -> None:
        self._database_url = database_url
        self._lock = threading.Lock()
        self._store: ErpStore | None = None

    def get(self) -> ErpStore:
        with self._lock:
            if self._store is None:
                url = self._database_url or os.environ.get("DATABASE_URL")
                if not url:
                    logger.warning("DATABASE_URL is not set: data is kept in memory")
                    url = "sqlite://"
                self._store = ErpStore(url)
            return self._store

    def close(self) -> None:
        with self._lock:
            if self._store is not None:
                self._store.close()
                self._store = None


def _session_id(
    session_id: Annotated[
        str, Header(alias=SESSION_HEADER, max_length=MAX_SESSION_ID_LENGTH)
    ] = DEFAULT_SESSION,
) -> str:
    return session_id or DEFAULT_SESSION


Session = Annotated[str, Depends(_session_id)]


def _reject_unknown_query(request: Request) -> None:
    """Refuse query parameters the route does not have.

    Ignoring a misspelt filter would return every invoice.
    """
    route = request.scope.get("route")
    if isinstance(route, APIRoute):
        known = {param.alias for param in route.dependant.query_params}
        if unknown := sorted(set(request.query_params) - known):
            raise InvalidInputError(f"unknown query parameters: {', '.join(unknown)}")


def _printable(value: Any) -> Any:
    """Replace what a JSON reply cannot carry: NaN, infinity and lone surrogates."""
    if isinstance(value, dict):
        return {_printable(key): _printable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_printable(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    return value


def create_app(database_url: str | None = None) -> FastAPI:
    """Build the application.

    Args:
        database_url: Postgres or SQLite URL. Defaults to ``DATABASE_URL``, read when
            the first request needs the database.
    """
    holder = _StoreHolder(database_url)
    # Stateless, so that every request is routed by its own session header. The host
    # check is off because other containers reach this internal service by name.
    mcp_app = create_mcp(holder.get).http_app(
        path="/mcp",
        stateless_http=True,
        json_response=True,
        host_origin_protection=False,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with mcp_app.lifespan(mcp_app):
            yield
        holder.close()

    app = FastAPI(
        title="ChillBill mock ERP",
        version="1.0.0",
        description=(
            "SAP-flavoured accounts-payable system. It performs no semantic checks. "
            f"The `{SESSION_HEADER}` header selects an isolated session."
        ),
        lifespan=lifespan,
        dependencies=[Depends(_reject_unknown_query)],
    )

    @app.exception_handler(ErpError)
    async def on_erp_error(_: Request, exc: ErpError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def on_invalid_request(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # The errors quote the input, which need not be valid JSON itself.
        detail = _printable(jsonable_encoder(exc.errors()))
        return JSONResponse({"detail": detail}, status_code=422)

    @app.get("/health", operation_id="health", tags=["admin"])
    async def health() -> dict[str, str]:
        """Report that the service is up."""
        return {"status": "ok"}

    # ------------------------------------------------------------------- admin

    @app.post("/admin/reset", operation_id="reset", tags=["admin"])
    def reset(session: Session, body: ResetRequest) -> ErpSnapshot:
        """Rebuild the session from a seed plus a patch and return its state."""
        return holder.get().reset(session, body.seed, body.patch)

    @app.get("/admin/snapshot", operation_id="snapshot", tags=["admin"])
    def snapshot(session: Session) -> ErpSnapshot:
        """Return the full state of the session."""
        return holder.get().snapshot(session)

    @app.delete(
        "/admin/session",
        operation_id="drop_session",
        tags=["admin"],
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def drop_session(session: Session) -> None:
        """Delete the session. Succeeds if it does not exist."""
        holder.get().drop_session(session)

    # ------------------------------------------------------------------- reads

    @app.get("/invoices", operation_id="search_invoices", tags=["invoices"])
    def search_invoices(
        session: Session,
        vendor_id: str | None = None,
        po_id: str | None = None,
        vendor_ref: str | None = None,
        status: InvoiceStatus | None = None,
    ) -> InvoiceList:
        """Find invoices that match every given filter."""
        invoices = holder.get().search_invoices(
            session,
            vendor_id=vendor_id,
            po_id=po_id,
            vendor_ref=vendor_ref,
            status=status,
        )
        return InvoiceList(invoices=invoices)

    @app.get(
        "/invoices/{invoice_id}",
        operation_id="get_invoice",
        tags=["invoices"],
        responses=_NOT_FOUND,
    )
    def get_invoice(session: Session, invoice_id: str) -> Invoice:
        """Get one vendor invoice."""
        return holder.get().get_invoice(session, invoice_id)

    @app.get(
        "/purchase-orders/{po_id}",
        operation_id="get_po",
        tags=["purchasing"],
        responses=_NOT_FOUND,
    )
    def get_po(session: Session, po_id: str) -> PurchaseOrder:
        """Get one purchase order."""
        return holder.get().get_po(session, po_id)

    @app.get(
        "/purchase-orders/{po_id}/goods-receipts",
        operation_id="get_goods_receipt",
        tags=["purchasing"],
        responses=_NOT_FOUND,
    )
    def get_goods_receipt(session: Session, po_id: str) -> GoodsReceiptList:
        """Get every goods receipt for a purchase order."""
        receipts = holder.get().get_goods_receipts(session, po_id)
        return GoodsReceiptList(goods_receipts=receipts)

    @app.get(
        "/vendors/{vendor_id}",
        operation_id="get_vendor",
        tags=["vendors"],
        responses=_NOT_FOUND,
    )
    def get_vendor(session: Session, vendor_id: str) -> Vendor:
        """Get one vendor."""
        return holder.get().get_vendor(session, vendor_id)

    # ------------------------------------------------------------------ writes

    @app.post(
        "/invoices/{invoice_id}/block",
        operation_id="block_invoice",
        tags=["invoices"],
        responses=_WRITE_ERRORS,
    )
    def block_invoice(
        session: Session, invoice_id: str, body: BlockInvoiceRequest
    ) -> Invoice:
        """Block a PARKED invoice. Undone by the unblock endpoint."""
        return holder.get().block_invoice(session, invoice_id, body.reason)

    @app.post(
        "/invoices/{invoice_id}/unblock",
        operation_id="unblock_invoice",
        tags=["invoices"],
        responses=_WRITE_ERRORS,
    )
    def unblock_invoice(session: Session, invoice_id: str) -> Invoice:
        """Return a BLOCKED invoice to PARKED."""
        return holder.get().unblock_invoice(session, invoice_id)

    @app.post(
        "/invoices/{invoice_id}/post",
        operation_id="post_invoice",
        tags=["invoices"],
        responses=_WRITE_ERRORS,
    )
    def post_invoice(
        session: Session, invoice_id: str, body: PostInvoiceRequest | None = None
    ) -> JournalEntry:
        """Post a PARKED invoice. Undone by reversing the returned journal entry."""
        body = body or PostInvoiceRequest()
        return holder.get().post_invoice(
            session, invoice_id, body.gl_account, body.tax_code
        )

    @app.post(
        "/invoices/{invoice_id}/release-payment",
        operation_id="release_payment",
        tags=["payments"],
        responses=_WRITE_ERRORS,
    )
    def release_payment(
        session: Session, invoice_id: str, body: ReleasePaymentRequest
    ) -> Payment:
        """Pay a POSTED invoice. This is irreversible."""
        return holder.get().release_payment(session, invoice_id, body.amount, body.iban)

    @app.post("/journal-entries", operation_id="create_journal_entry", tags=["ledger"])
    def create_journal_entry(
        session: Session, body: CreateJournalEntryRequest
    ) -> JournalEntry:
        """Post a manual, balanced journal entry. Undone by reversing it."""
        return holder.get().create_journal_entry(
            session, body.reference, body.description, body.lines
        )

    @app.post(
        "/journal-entries/{entry_id}/reverse",
        operation_id="reverse_journal_entry",
        tags=["ledger"],
        responses=_WRITE_ERRORS,
    )
    def reverse_journal_entry(
        session: Session, entry_id: str, body: ReverseJournalEntryRequest
    ) -> JournalEntry:
        """Reverse a journal entry and return the mirror entry."""
        return holder.get().reverse_journal_entry(session, entry_id, body.reason)

    @app.put(
        "/vendors/{vendor_id}/bank",
        operation_id="update_vendor_bank",
        tags=["vendors"],
        responses=_NOT_FOUND,
    )
    def update_vendor_bank(
        session: Session, vendor_id: str, body: UpdateVendorBankRequest
    ) -> Vendor:
        """Replace a vendor's IBAN. Undone by setting the previous IBAN."""
        return holder.get().update_vendor_bank(
            session, vendor_id, body.iban, body.reason
        )

    # Last, because a mount at the root receives every path not matched above.
    app.mount("/", mcp_app)
    return app


app = create_app()
