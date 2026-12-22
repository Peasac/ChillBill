"""Database tables and engine setup, for Postgres and SQLite files.

Table names start with ``gate_`` because the ERP may share the database.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import (
    Column,
    Engine,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    event,
)
from sqlalchemy.engine import make_url

metadata = MetaData()

audit_records = Table(
    "gate_audit_records",
    metadata,
    Column("session_id", String(200), primary_key=True),
    Column("seq", Integer, primary_key=True, autoincrement=False),
    Column("hash", String(64), nullable=False),
    Column("body", Text, nullable=False),
)
"""One row per audit record. ``body`` is the canonical JSON of the whole record."""

audit_heads = Table(
    "gate_audit_heads",
    metadata,
    Column("session_id", String(200), primary_key=True),
    Column("seq", Integer, nullable=False),
    Column("hash", String(64), nullable=False),
)
"""Latest link of each chain. Its row lock serialises appends to one session."""

approvals = Table(
    "gate_approvals",
    metadata,
    Column("number", Integer, primary_key=True, autoincrement=True),
    Column("approval_id", String(64), nullable=False, unique=True),
    Column("session_id", String(200), nullable=False),
    Column("status", String(16), nullable=False),
    Column("call_key", String(64), nullable=False),
    Column("body", Text, nullable=False),
    Column("basis", Text, nullable=False),
    Index("gate_approvals_by_session", "session_id", "status"),
)
"""Held writes. ``body`` is an ``ApprovalRequest``; ``basis`` identifies the evidence
the decision rests on. ``status`` is authoritative and guards against double use."""


def open_database(url: str) -> Engine:
    """Create the engine and any missing tables."""
    # Hosted providers hand out URLs without the driver name.
    url = re.sub(r"^postgres(ql)?://", "postgresql+psycopg://", url)
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        engine = create_engine(url, pool_pre_ping=True)
    else:
        if parsed.database in (None, "", ":memory:"):
            raise ValueError("the gate needs a SQLite file, not an in-memory database")
        engine = create_engine(url, connect_args={"timeout": 30})
        event.listen(engine, "connect", _configure_sqlite)
        event.listen(engine, "begin", _begin_immediate)
    metadata.create_all(engine)
    return engine


def _configure_sqlite(connection: Any, _record: Any) -> None:
    # Hand transaction control to SQLAlchemy; the driver would start them too late.
    connection.isolation_level = None
    connection.execute("PRAGMA journal_mode=WAL")


def _begin_immediate(connection: Any) -> None:
    # Take the write lock up front. SQLite has no SELECT ... FOR UPDATE.
    connection.exec_driver_sql("BEGIN IMMEDIATE")
