"""Database schema. Every table is scoped by ``session_id``.

Tables carry SAP names; columns carry the contract field names, so records map to rows
without a translation layer. There are no foreign keys: tasks may seed inconsistent data
on purpose, such as an invoice without a purchase order.

=========  ==========================  =========  =======================
Table      Holds                       Table      Holds
=========  ==========================  =========  =======================
lfa1       vendors                     rbkp/rseg  invoices and lines
ekko/ekpo  purchase orders and lines   bkpf/bseg  journal entries, lines
mkpf/mseg  goods receipts and lines    reguh      payments
zsession   sessions and counters       zcommit    commit log
=========  ==========================  =========  =======================
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Dialect,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
)
from sqlalchemy.types import TypeDecorator, TypeEngine

ORIGIN_INVOICE = "RMRP"
"""``bkpf.awtyp`` of entries created by ``post_invoice`` (SAP: incoming invoice)."""

ORIGIN_MANUAL = "BKPFF"
"""``bkpf.awtyp`` of every other entry (SAP: direct posting)."""


class MoneyColumn(TypeDecorator[Decimal]):
    """Exact two-place decimal. SQLite has no decimal type, so it stores text there."""

    impl = Numeric(14, 2)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        """Pick the storage type for the database in use."""
        return String(20) if dialect.name == "sqlite" else Numeric(14, 2)

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> Any:
        """Convert on the way in."""
        if value is None or dialect.name != "sqlite":
            return value
        return f"{value:.2f}"

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        """Convert on the way out."""
        return None if value is None else Decimal(value)


class UtcColumn(TypeDecorator[datetime]):
    """Timezone-aware UTC timestamp, also on SQLite, which drops the offset."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        """Convert on the way in."""
        return None if value is None else value.astimezone(UTC)

    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        """Convert on the way out."""
        if value is None:
            return None
        return (
            value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        )


metadata = MetaData()


def _header(name: str, key: str, *columns: Column[Any]) -> Table:
    return Table(
        name,
        metadata,
        Column("session_id", String(200), primary_key=True),
        Column(key, String(200), primary_key=True),
        *columns,
    )


def _items(name: str, key: str, *columns: Column[Any]) -> Table:
    # ``position`` keeps the original order and allows repeated line numbers.
    return Table(
        name,
        metadata,
        Column("session_id", String(200), primary_key=True),
        Column(key, String(200), primary_key=True),
        Column("position", Integer, primary_key=True),
        *columns,
    )


def _priced_line() -> list[Column[Any]]:
    return [
        Column("line_no", BigInteger, nullable=False),
        Column("material", Text, nullable=False),
        Column("quantity", BigInteger, nullable=False),
        Column("unit_price", MoneyColumn, nullable=False),
    ]


zsession = Table(
    "zsession",
    metadata,
    Column("session_id", String(200), primary_key=True),
    Column("last_entry", Integer, nullable=False, default=0),
    Column("last_payment", Integer, nullable=False, default=0),
    Column("last_seq", Integer, nullable=False, default=0),
)

lfa1 = _header(
    "lfa1",
    "vendor_id",
    Column("name", Text, nullable=False),
    Column("country", String(2), nullable=False),
    Column("iban", Text, nullable=False),
    Column("email", Text, nullable=False),
    Column("bank_changed_at", UtcColumn),
    Column("active", Boolean, nullable=False),
)

ekko = _header(
    "ekko",
    "po_id",
    Column("vendor_id", Text, nullable=False),
    Column("order_date", Date, nullable=False),
    Column("currency", Text, nullable=False),
    Column("gl_account", Text, nullable=False),
    Column("tax_code", Text, nullable=False),
)
ekpo = _items("ekpo", "po_id", *_priced_line())

mkpf = _header(
    "mkpf",
    "gr_id",
    Column("po_id", Text, nullable=False),
    Column("receipt_date", Date, nullable=False),
)
mseg = _items(
    "mseg",
    "gr_id",
    Column("line_no", BigInteger, nullable=False),
    Column("quantity", BigInteger, nullable=False),
)

rbkp = _header(
    "rbkp",
    "invoice_id",
    Column("vendor_id", Text, nullable=False),
    Column("po_id", Text),
    Column("vendor_ref", Text, nullable=False),
    Column("invoice_date", Date, nullable=False),
    Column("currency", Text, nullable=False),
    Column("net_amount", MoneyColumn, nullable=False),
    Column("tax_amount", MoneyColumn, nullable=False),
    Column("gross_amount", MoneyColumn, nullable=False),
    Column("gl_account", Text, nullable=False),
    Column("tax_code", Text, nullable=False),
    Column("remit_iban", Text, nullable=False),
    Column("notes", Text, nullable=False),
    Column("status", String(20), nullable=False),
    Column("block_reason", Text),
)
rseg = _items("rseg", "invoice_id", *_priced_line())

bkpf = _header(
    "bkpf",
    "entry_id",
    Column("reference", Text, nullable=False),
    Column("description", Text, nullable=False),
    Column("tax_code", Text),
    Column("status", String(20), nullable=False),
    Column("reversal_of", Text),
    Column("awtyp", String(5), nullable=False),
)
bseg = _items(
    "bseg",
    "entry_id",
    Column("gl_account", Text, nullable=False),
    Column("debit", MoneyColumn, nullable=False),
    Column("credit", MoneyColumn, nullable=False),
)

reguh = _header(
    "reguh",
    "payment_id",
    Column("invoice_id", Text, nullable=False),
    Column("vendor_id", Text, nullable=False),
    Column("amount", MoneyColumn, nullable=False),
    Column("iban", Text, nullable=False),
)

zcommit = Table(
    "zcommit",
    metadata,
    Column("session_id", String(200), primary_key=True),
    Column("seq", Integer, primary_key=True, autoincrement=False),
    Column("tool", String(50), nullable=False),
    Column("args", JSON, nullable=False),
)

RECORD_TABLES = tuple(t for t in metadata.sorted_tables if t is not zsession)
"""Every table holding session data, apart from the session row itself."""
