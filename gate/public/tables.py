"""Tables of the public deployment. Created only when it is switched on."""

from __future__ import annotations

from sqlalchemy import BigInteger, Column, Integer, MetaData, String, Table

metadata = MetaData()

sandbox_sessions = Table(
    "gate_sandbox_sessions",
    metadata,
    Column("session_id", String(200), primary_key=True),
    Column("expires_at", BigInteger, nullable=False),
)
"""Sessions the sandbox created, and so the only ones it may ever delete."""

llm_budget = Table(
    "gate_llm_budget",
    metadata,
    Column("day", String(10), primary_key=True),
    Column("calls", Integer, nullable=False),
    Column("cost_micros", BigInteger, nullable=False),
)
"""LLM use per UTC day. The cost is in millionths of a US dollar."""
