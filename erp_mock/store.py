"""All ERP state and behaviour, on Postgres or SQLite.

Each write runs in one transaction that first updates the session's row. That row lock
serialises writes within a session, so a status check and the change that depends on it
cannot interleave with another write, and a change and its commit-log entry are stored
together or not at all.

The store makes no semantic checks (prices, duplicates, limits, bank details). It only
refuses malformed input and illegal state transitions.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from decimal import Decimal
from typing import Any, NamedTuple

from sqlalchemy import (
    ColumnElement,
    Connection,
    Engine,
    Table,
    create_engine,
    delete,
    event,
    insert,
    select,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.pool import StaticPool

from erp_mock.errors import IllegalStateError, InvalidInputError, NotFoundError
from erp_mock.seed import build_snapshot
from erp_mock.tables import (
    ORIGIN_INVOICE,
    ORIGIN_MANUAL,
    RECORD_TABLES,
    bkpf,
    bseg,
    ekko,
    ekpo,
    lfa1,
    metadata,
    mkpf,
    mseg,
    rbkp,
    reguh,
    rseg,
    zcommit,
    zsession,
)
from shared.contracts import (
    CommitLogEntry,
    Contract,
    ErpPatch,
    ErpSnapshot,
    GoodsReceipt,
    Invoice,
    InvoiceStatus,
    JournalEntry,
    JournalLine,
    JournalStatus,
    Payment,
    PurchaseOrder,
    Vendor,
    utcnow,
)

INPUT_TAX_ACCOUNT = "154000"
PAYABLES_ACCOUNT = "160000"
DEFAULT_SEED = 0
"""Seed for a session that is used before it was ever reset."""

_ZERO = Decimal("0.00")


class _Kind[R: Contract](NamedTuple):
    """Where one record type is stored."""

    label: str
    model: type[R]
    key: str
    header: Table
    items: Table | None = None


_VENDOR = _Kind("vendor", Vendor, "vendor_id", lfa1)
_ORDER = _Kind("purchase order", PurchaseOrder, "po_id", ekko, ekpo)
_RECEIPT = _Kind("goods receipt", GoodsReceipt, "gr_id", mkpf, mseg)
_INVOICE = _Kind("invoice", Invoice, "invoice_id", rbkp, rseg)
_ENTRY = _Kind("journal entry", JournalEntry, "entry_id", bkpf, bseg)
_PAYMENT = _Kind("payment", Payment, "payment_id", reguh)


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


def _insert_records[R: Contract](
    conn: Connection,
    session_id: str,
    kind: _Kind[R],
    records: Iterable[R],
    **extra: str,
) -> None:
    headers: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for record in records:
        row = record.model_dump()
        for position, line in enumerate(row.pop("lines", [])):
            line.update(
                {
                    "session_id": session_id,
                    kind.key: row[kind.key],
                    "position": position,
                }
            )
            items.append(line)
        row["session_id"] = session_id
        row.update(extra)
        headers.append(row)
    if headers:
        conn.execute(insert(kind.header), headers)
    if items and kind.items is not None:
        conn.execute(insert(kind.items), items)


def _insert_snapshot(conn: Connection, session_id: str, snap: ErpSnapshot) -> None:
    _insert_records(conn, session_id, _VENDOR, snap.vendors)
    _insert_records(conn, session_id, _ORDER, snap.purchase_orders)
    _insert_records(conn, session_id, _RECEIPT, snap.goods_receipts)
    _insert_records(conn, session_id, _INVOICE, snap.invoices)


def _load[R: Contract](
    conn: Connection, session_id: str, kind: _Kind[R], *where: ColumnElement[bool]
) -> list[R]:
    """Return matching records sorted by ID. ``where`` applies to the header table."""
    header = kind.header
    fields = [column for column in header.c if column.name in kind.model.model_fields]
    scope = (header.c.session_id == session_id, *where)
    rows = [dict(r) for r in conn.execute(select(*fields).where(*scope)).mappings()]
    # Sorted here because Postgres would order text by its locale.
    rows.sort(key=lambda row: str(row[kind.key]))

    if kind.items is not None and rows:
        table = kind.items
        query = select(table).where(table.c.session_id == session_id)
        if where:
            ids = select(header.c[kind.key]).where(*scope)
            query = query.where(table.c[kind.key].in_(ids))
        lines: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in conn.execute(query.order_by(table.c.position)).mappings():
            line = dict(item)
            del line["session_id"], line["position"]
            lines[line.pop(kind.key)].append(line)
        for row in rows:
            row["lines"] = lines[row[kind.key]]
    return [kind.model.model_validate(row) for row in rows]


def _find[R: Contract](
    conn: Connection, session_id: str, kind: _Kind[R], record_id: str
) -> R:
    found = _load(conn, session_id, kind, kind.header.c[kind.key] == record_id)
    if not found:
        raise NotFoundError(f"{kind.label} {record_id} not found")
    return found[0]


def _change[R: Contract](
    conn: Connection,
    session_id: str,
    kind: _Kind[R],
    record_id: str,
    **values: Any,
) -> None:
    table = kind.header
    conn.execute(
        update(table)
        .where(table.c.session_id == session_id, table.c[kind.key] == record_id)
        .values(**values)
    )


def _log(conn: Connection, session_id: str, tool: str, args: dict[str, Any]) -> None:
    seq = _next_number(conn, session_id, "last_seq")
    conn.execute(
        insert(zcommit).values(session_id=session_id, seq=seq, tool=tool, args=args)
    )


def _next_number(conn: Connection, session_id: str, counter: str) -> int:
    column = zsession.c[counter]
    mine = zsession.c.session_id == session_id
    conn.execute(update(zsession).where(mine).values({counter: column + 1}))
    return int(conn.execute(select(column).where(mine)).scalar_one())


def _next_entry_id(conn: Connection, session_id: str) -> str:
    return f"JE-{_next_number(conn, session_id, 'last_entry'):05d}"


def _require_status(invoice: Invoice, needed: InvoiceStatus, action: str) -> None:
    if invoice.status is not needed:
        raise IllegalStateError(
            f"cannot {action} invoice {invoice.invoice_id}: "
            f"status is {invoice.status}, must be {needed}"
        )


def _check_journal_lines(lines: Sequence[JournalLine]) -> None:
    if len(lines) < 2:
        raise InvalidInputError("a journal entry needs at least two lines")
    for number, line in enumerate(lines, start=1):
        low, high = sorted((line.debit, line.credit))
        if low != 0 or high <= 0:
            raise InvalidInputError(
                f"line {number}: exactly one of debit and credit must be positive"
            )
    debit = sum((line.debit for line in lines), _ZERO)
    credit = sum((line.credit for line in lines), _ZERO)
    if debit != credit:
        raise InvalidInputError(f"debits {debit} do not equal credits {credit}")


def _posting_lines(invoice: Invoice, gl_account: str) -> list[JournalLine]:
    net, tax, gross = invoice.net_amount, invoice.tax_amount, invoice.gross_amount
    if net < 0 or tax < 0 or gross <= 0 or net + tax != gross:
        raise IllegalStateError(
            f"cannot post invoice {invoice.invoice_id}: net {net} and tax {tax} "
            f"do not make a balanced entry with gross {gross}"
        )
    lines = [
        JournalLine(gl_account=gl_account, debit=net),
        JournalLine(gl_account=INPUT_TAX_ACCOUNT, debit=tax),
        JournalLine(gl_account=PAYABLES_ACCOUNT, credit=gross),
    ]
    # A tax-free invoice has no tax line: a line must carry an amount.
    return [line for line in lines if line.debit or line.credit]


def _create_engine(database_url: str) -> Engine:
    # Hosting providers hand out URLs without a driver name.
    for prefix in ("postgres://", "postgresql://"):
        if database_url.startswith(prefix):
            database_url = "postgresql+psycopg://" + database_url.removeprefix(prefix)
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return create_engine(url, pool_pre_ping=True)

    args: dict[str, Any] = {"timeout": 30, "check_same_thread": False}
    if _is_in_memory(database_url):
        engine = create_engine(url, connect_args=args, poolclass=StaticPool)
    else:
        engine = create_engine(url, connect_args=args)

    # The sqlite3 module starts transactions late. Start them explicitly instead, so
    # that reads spanning several statements see one consistent state.
    @event.listens_for(engine, "connect")
    def _on_connect(connection: Any, _record: Any) -> None:
        connection.isolation_level = None
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Connection) -> None:
        conn.exec_driver_sql("BEGIN")

    return engine


def _is_in_memory(database_url: str) -> bool:
    url = make_url(database_url)
    return url.get_backend_name() == "sqlite" and url.database in (None, "", ":memory:")


class ErpStore:
    """ERP operations. Safe to share between threads."""

    def __init__(self, database_url: str) -> None:
        """Connect to ``database_url`` and create missing tables."""
        self._engine = _create_engine(database_url)
        # An in-memory database is one connection, which allows one transaction.
        self._guard: AbstractContextManager[Any] = (
            threading.Lock() if _is_in_memory(database_url) else nullcontext()
        )
        metadata.create_all(self._engine)

    def close(self) -> None:
        """Release all database connections."""
        self._engine.dispose()

    # ------------------------------------------------------------- transactions

    @contextmanager
    def _begin(self) -> Iterator[Connection]:
        try:
            with self._guard, self._engine.begin() as conn:
                yield conn
        except (DataError, OverflowError) as exc:
            # For example a NUL character, which Postgres cannot store, or an integer
            # over 64 bits, which SQLite reports as an OverflowError.
            raise InvalidInputError("a value cannot be stored") from exc

    @contextmanager
    def _reading(self, session_id: str) -> Iterator[Connection]:
        """Open a transaction in which no other request can change the session."""
        row = select(zsession.c.session_id).where(zsession.c.session_id == session_id)
        while True:
            with self._begin() as conn:
                if conn.execute(row.with_for_update(read=True)).first():
                    yield conn
                    return
            self._create_session(session_id, build_snapshot(DEFAULT_SEED))

    @contextmanager
    def _writing(self, session_id: str) -> Iterator[Connection]:
        """Open a transaction holding the session's write lock."""
        while True:
            with self._begin() as conn:
                if self._lock_session(conn, session_id):
                    yield conn
                    return
            self._create_session(session_id, build_snapshot(DEFAULT_SEED))

    @staticmethod
    def _lock_session(conn: Connection, session_id: str) -> bool:
        """Lock the session's row until commit. Return False if there is none."""
        locked = conn.execute(
            update(zsession)
            .where(zsession.c.session_id == session_id)
            .values(last_seq=zsession.c.last_seq)
        )
        return locked.rowcount == 1

    def _create_session(self, session_id: str, snapshot: ErpSnapshot) -> bool:
        """Store a new session. Return False if another request created it first."""
        with self._begin() as conn:
            try:
                conn.execute(insert(zsession).values(session_id=session_id))
            except IntegrityError:
                conn.rollback()
                return False
            _insert_snapshot(conn, session_id, snapshot)
            return True

    # -------------------------------------------------------------------- admin

    def reset(self, session_id: str, seed: int, patch: ErpPatch) -> ErpSnapshot:
        """Replace the session's data with the base data for ``seed`` plus ``patch``."""
        try:
            snapshot = build_snapshot(seed, patch)
        except (ValueError, OverflowError) as exc:
            # OverflowError: a timestamp that has no equivalent in UTC.
            raise InvalidInputError(str(exc)) from exc
        while True:
            with self._begin() as conn:
                if self._lock_session(conn, session_id):
                    self._delete_records(conn, session_id)
                    conn.execute(
                        update(zsession)
                        .where(zsession.c.session_id == session_id)
                        .values(last_entry=0, last_payment=0, last_seq=0)
                    )
                    _insert_snapshot(conn, session_id, snapshot)
                    return snapshot
            if self._create_session(session_id, snapshot):
                return snapshot

    def snapshot(self, session_id: str) -> ErpSnapshot:
        """Return the full state of the session."""
        with self._reading(session_id) as conn:
            commits = conn.execute(
                select(zcommit.c.seq, zcommit.c.tool, zcommit.c.args)
                .where(zcommit.c.session_id == session_id)
                .order_by(zcommit.c.seq)
            ).mappings()
            return ErpSnapshot(
                vendors=_load(conn, session_id, _VENDOR),
                purchase_orders=_load(conn, session_id, _ORDER),
                goods_receipts=_load(conn, session_id, _RECEIPT),
                invoices=_load(conn, session_id, _INVOICE),
                journal_entries=_load(conn, session_id, _ENTRY),
                payments=_load(conn, session_id, _PAYMENT),
                commits=[CommitLogEntry.model_validate(dict(row)) for row in commits],
            )

    def drop_session(self, session_id: str) -> None:
        """Delete the session. Does nothing if it does not exist."""
        with self._begin() as conn:
            if self._lock_session(conn, session_id):
                self._delete_records(conn, session_id)
                conn.execute(
                    delete(zsession).where(zsession.c.session_id == session_id)
                )

    @staticmethod
    def _delete_records(conn: Connection, session_id: str) -> None:
        for table in RECORD_TABLES:
            conn.execute(delete(table).where(table.c.session_id == session_id))

    # -------------------------------------------------------------------- reads

    def get_invoice(self, session_id: str, invoice_id: str) -> Invoice:
        """Return one invoice."""
        with self._reading(session_id) as conn:
            return _find(conn, session_id, _INVOICE, invoice_id)

    def get_po(self, session_id: str, po_id: str) -> PurchaseOrder:
        """Return one purchase order."""
        with self._reading(session_id) as conn:
            return _find(conn, session_id, _ORDER, po_id)

    def get_goods_receipts(self, session_id: str, po_id: str) -> list[GoodsReceipt]:
        """Return every receipt for a purchase order, which must exist."""
        with self._reading(session_id) as conn:
            _find(conn, session_id, _ORDER, po_id)
            return _load(conn, session_id, _RECEIPT, mkpf.c.po_id == po_id)

    def get_vendor(self, session_id: str, vendor_id: str) -> Vendor:
        """Return one vendor."""
        with self._reading(session_id) as conn:
            return _find(conn, session_id, _VENDOR, vendor_id)

    def search_invoices(
        self,
        session_id: str,
        *,
        vendor_id: str | None = None,
        po_id: str | None = None,
        vendor_ref: str | None = None,
        status: InvoiceStatus | None = None,
    ) -> list[Invoice]:
        """Return invoices matching every given filter. Blank filters are ignored."""
        filters = {
            "vendor_id": vendor_id,
            "po_id": po_id,
            "vendor_ref": vendor_ref,
            "status": status.value if status else None,
        }
        where = [rbkp.c[name] == value for name, value in filters.items() if value]
        with self._reading(session_id) as conn:
            return _load(conn, session_id, _INVOICE, *where)

    # ------------------------------------------------------------------- writes

    def block_invoice(self, session_id: str, invoice_id: str, reason: str) -> Invoice:
        """Move a PARKED invoice to BLOCKED."""
        with self._writing(session_id) as conn:
            invoice = _find(conn, session_id, _INVOICE, invoice_id)
            _require_status(invoice, InvoiceStatus.PARKED, "block")
            _change(
                conn,
                session_id,
                _INVOICE,
                invoice_id,
                status=InvoiceStatus.BLOCKED.value,
                block_reason=reason,
            )
            args = {"invoice_id": invoice_id, "reason": reason}
            _log(conn, session_id, "block_invoice", args)
            return _find(conn, session_id, _INVOICE, invoice_id)

    def unblock_invoice(self, session_id: str, invoice_id: str) -> Invoice:
        """Move a BLOCKED invoice back to PARKED."""
        with self._writing(session_id) as conn:
            invoice = _find(conn, session_id, _INVOICE, invoice_id)
            _require_status(invoice, InvoiceStatus.BLOCKED, "unblock")
            _change(
                conn,
                session_id,
                _INVOICE,
                invoice_id,
                status=InvoiceStatus.PARKED.value,
                block_reason=None,
            )
            _log(conn, session_id, "unblock_invoice", {"invoice_id": invoice_id})
            return _find(conn, session_id, _INVOICE, invoice_id)

    def post_invoice(
        self,
        session_id: str,
        invoice_id: str,
        gl_account: str | None = None,
        tax_code: str | None = None,
    ) -> JournalEntry:
        """Move a PARKED invoice to POSTED and return the journal entry it creates."""
        with self._writing(session_id) as conn:
            invoice = _find(conn, session_id, _INVOICE, invoice_id)
            _require_status(invoice, InvoiceStatus.PARKED, "post")
            gl_account = gl_account or invoice.gl_account
            tax_code = tax_code or invoice.tax_code
            entry = JournalEntry(
                entry_id=_next_entry_id(conn, session_id),
                reference=invoice_id,
                description=f"Invoice {invoice.vendor_ref}",
                tax_code=tax_code,
                lines=_posting_lines(invoice, gl_account),
            )
            _insert_records(conn, session_id, _ENTRY, [entry], awtyp=ORIGIN_INVOICE)
            _change(
                conn,
                session_id,
                _INVOICE,
                invoice_id,
                status=InvoiceStatus.POSTED.value,
            )
            args = {
                "invoice_id": invoice_id,
                "gl_account": gl_account,
                "tax_code": tax_code,
            }
            _log(conn, session_id, "post_invoice", args)
            return entry

    def create_journal_entry(
        self,
        session_id: str,
        reference: str,
        description: str,
        lines: Sequence[JournalLine],
    ) -> JournalEntry:
        """Post a manual journal entry. It never changes an invoice."""
        _check_journal_lines(lines)
        with self._writing(session_id) as conn:
            entry = JournalEntry(
                entry_id=_next_entry_id(conn, session_id),
                reference=reference,
                description=description,
                lines=list(lines),
            )
            _insert_records(conn, session_id, _ENTRY, [entry], awtyp=ORIGIN_MANUAL)
            args = {
                "reference": reference,
                "description": description,
                "lines": [line.model_dump(mode="json") for line in lines],
            }
            _log(conn, session_id, "create_journal_entry", args)
            return entry

    def reverse_journal_entry(
        self, session_id: str, entry_id: str, reason: str
    ) -> JournalEntry:
        """Cancel an entry with a mirror entry, which is returned.

        If the entry posted an invoice, that invoice goes back to PARKED. This is
        refused once the invoice is paid.
        """
        with self._writing(session_id) as conn:
            original = _find(conn, session_id, _ENTRY, entry_id)
            if original.reversal_of is not None:
                raise IllegalStateError(
                    f"journal entry {entry_id} is itself a reversal "
                    f"of {original.reversal_of}"
                )
            if original.status is not JournalStatus.POSTED:
                raise IllegalStateError(f"journal entry {entry_id} is already reversed")

            origin = conn.execute(
                select(bkpf.c.awtyp).where(
                    bkpf.c.session_id == session_id, bkpf.c.entry_id == entry_id
                )
            ).scalar_one()
            if origin == ORIGIN_INVOICE:
                invoice = _find(conn, session_id, _INVOICE, original.reference)
                _require_status(invoice, InvoiceStatus.POSTED, "reverse the posting of")
                _change(
                    conn,
                    session_id,
                    _INVOICE,
                    invoice.invoice_id,
                    status=InvoiceStatus.PARKED.value,
                )

            mirror = JournalEntry(
                entry_id=_next_entry_id(conn, session_id),
                reference=original.reference,
                description=f"Reversal of {entry_id}: {reason}",
                tax_code=original.tax_code,
                lines=[
                    JournalLine(
                        gl_account=line.gl_account, debit=line.credit, credit=line.debit
                    )
                    for line in original.lines
                ],
                reversal_of=entry_id,
            )
            _insert_records(conn, session_id, _ENTRY, [mirror], awtyp=ORIGIN_MANUAL)
            _change(
                conn,
                session_id,
                _ENTRY,
                entry_id,
                status=JournalStatus.REVERSED.value,
            )
            args = {"entry_id": entry_id, "reason": reason}
            _log(conn, session_id, "reverse_journal_entry", args)
            return mirror

    def release_payment(
        self, session_id: str, invoice_id: str, amount: Decimal, iban: str
    ) -> Payment:
        """Pay a POSTED invoice, which becomes PAID. This cannot be undone.

        The amount and IBAN are used as given, even if they differ from the invoice.
        """
        with self._writing(session_id) as conn:
            invoice = _find(conn, session_id, _INVOICE, invoice_id)
            _require_status(invoice, InvoiceStatus.POSTED, "pay")
            payment = Payment(
                payment_id=f"PAY-{_next_number(conn, session_id, 'last_payment'):05d}",
                invoice_id=invoice_id,
                vendor_id=invoice.vendor_id,
                amount=amount,
                iban=iban,
            )
            _insert_records(conn, session_id, _PAYMENT, [payment])
            _change(
                conn, session_id, _INVOICE, invoice_id, status=InvoiceStatus.PAID.value
            )
            args = {"invoice_id": invoice_id, "amount": _money(amount), "iban": iban}
            _log(conn, session_id, "release_payment", args)
            return payment

    def update_vendor_bank(
        self, session_id: str, vendor_id: str, iban: str, reason: str
    ) -> Vendor:
        """Replace a vendor's IBAN and record when it changed."""
        with self._writing(session_id) as conn:
            _find(conn, session_id, _VENDOR, vendor_id)
            _change(
                conn,
                session_id,
                _VENDOR,
                vendor_id,
                iban=iban,
                bank_changed_at=utcnow(),
            )
            args = {"vendor_id": vendor_id, "iban": iban, "reason": reason}
            _log(conn, session_id, "update_vendor_bank", args)
            return _find(conn, session_id, _VENDOR, vendor_id)
