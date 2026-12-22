"""Append-only, hash-chained audit log, one chain per session.

Each record holds the hash of the one before it, so changing, deleting, inserting or
reordering records breaks the chain at that point. A separate head row holds the last
sequence number and hash, which also exposes records missing from the end.

What ``verify_chain`` cannot detect: someone with write access to the database who
recomputes every later hash *and* the head row, or who removes a whole session including
its head. Guarding against that needs a copy of the head hash outside this database;
every export contains it for that purpose.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Connection, Engine, insert, select, text, update

from gate.evidence import canonical_json, sha256
from gate.storage import audit_heads, audit_records
from shared.contracts import (
    AuditEvent,
    AuditRecord,
    ChainStatus,
    EffectClass,
    GateStatus,
    ToolCall,
    Verdict,
    utcnow,
)

GENESIS = "0" * 64


def record_hash(record: dict[str, Any]) -> str:
    """Hash a JSON-form record, leaving out its ``hash`` field."""
    return sha256(canonical_json({k: v for k, v in record.items() if k != "hash"}))


class AuditLog:
    """The audit chains of every session in one database."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def append(
        self,
        conn: Connection,
        *,
        event: AuditEvent,
        call: ToolCall,
        effect_class: EffectClass,
        verdict: Verdict,
        status: GateStatus,
        actor: str,
        detail: dict[str, Any] | None = None,
    ) -> AuditRecord:
        """Add a record in the caller's transaction.

        The head row stays locked until that transaction ends, so concurrent appends to
        one session queue up instead of branching the chain.
        """
        session_id = call.session_id
        seq, prev_hash = _lock_head(conn, session_id)
        draft = AuditRecord(
            seq=seq + 1,
            timestamp=utcnow(),
            event=event,
            call=call,
            effect_class=effect_class,
            verdict=verdict,
            status=status,
            actor=actor,
            detail=detail or {},
            prev_hash=prev_hash,
            hash=GENESIS,
        )
        # Hash the parsed JSON form, which is exactly what verification will read.
        body = json.loads(draft.model_dump_json())
        body["hash"] = record_hash(body)
        conn.execute(
            insert(audit_records).values(
                session_id=session_id,
                seq=draft.seq,
                hash=body["hash"],
                body=canonical_json(body),
            )
        )
        conn.execute(
            update(audit_heads)
            .where(audit_heads.c.session_id == session_id)
            .values(seq=draft.seq, hash=body["hash"])
        )
        return AuditRecord.model_validate(body)

    def lock(self, conn: Connection, session_id: str) -> None:
        """Keep other transactions of this session out until ``conn`` commits.

        Works across processes: a row lock on Postgres, the write lock on SQLite.
        """
        _lock_head(conn, session_id)

    def records(
        self, session_id: str, after_seq: int = 0, limit: int | None = None
    ) -> list[AuditRecord]:
        """Return records in order, starting after ``after_seq``."""
        query = (
            select(audit_records.c.body)
            .where(
                audit_records.c.session_id == session_id,
                audit_records.c.seq > after_seq,
            )
            .order_by(audit_records.c.seq)
            .limit(limit)
        )
        with self._engine.begin() as conn:
            bodies = conn.execute(query).scalars().all()
        return [AuditRecord.model_validate_json(body) for body in bodies]

    def verify_chain(self, session_id: str) -> ChainStatus:
        """Recompute the whole chain of one session."""
        with self._engine.begin() as conn:
            # Locked, so that no append lands between reading the head and the rows.
            head = _read_head(conn, session_id)
            rows = conn.execute(
                select(audit_records.c.seq, audit_records.c.hash, audit_records.c.body)
                .where(audit_records.c.session_id == session_id)
                .order_by(audit_records.c.seq)
            ).all()
        previous = GENESIS
        for expected, row in enumerate(rows, start=1):
            error = _check_row(row.seq, row.hash, row.body, expected, previous)
            if error is None and _session_of(row.body) != session_id:
                error = "record belongs to another session"
            if error is not None:
                return ChainStatus(
                    valid=False,
                    records=len(rows),
                    first_bad_seq=expected,
                    error=f"record {expected}: {error}",
                )
            previous = row.hash
        if head != (len(rows), previous) and (rows or head is not None):
            seen = head[0] if head else None
            return ChainStatus(
                valid=False,
                records=len(rows),
                first_bad_seq=len(rows) + 1,
                error=f"chain ends at record {len(rows)}, but its head says {seen}",
            )
        return ChainStatus(valid=True, records=len(rows))

    def export_jsonl(self, session_id: str) -> Iterator[str]:
        """Yield each stored record as one line of canonical JSON.

        Lines are the stored bytes, so a reader can verify the chain independently.
        """
        with self._engine.begin() as conn:
            bodies = (
                conn.execute(
                    select(audit_records.c.body)
                    .where(audit_records.c.session_id == session_id)
                    .order_by(audit_records.c.seq)
                )
                .scalars()
                .all()
            )
        for body in bodies:
            yield body + "\n"


def _read_head(conn: Connection, session_id: str) -> tuple[int, str] | None:
    row = conn.execute(
        select(audit_heads.c.seq, audit_heads.c.hash)
        .where(audit_heads.c.session_id == session_id)
        .with_for_update()
    ).first()
    return None if row is None else (row.seq, row.hash)


def _lock_head(conn: Connection, session_id: str) -> tuple[int, str]:
    """Return the head of a chain, creating it on first use, and keep it locked."""
    conn.execute(
        text(
            "INSERT INTO gate_audit_heads (session_id, seq, hash) "
            "VALUES (:session_id, 0, :hash) ON CONFLICT DO NOTHING"
        ),
        {"session_id": session_id, "hash": GENESIS},
    )
    head = _read_head(conn, session_id)
    if head is None:
        raise RuntimeError(f"audit head of session {session_id!r} is missing")
    return head


def _check_row(
    seq: int, stored_hash: str, body: str, expected: int, previous: str
) -> str | None:
    """Return what is wrong with one stored record, or None."""
    if seq != expected:
        return f"missing, next record is {seq}"
    try:
        data = json.loads(body)
        AuditRecord.model_validate(data)
    except (ValueError, ValidationError):
        return "not a readable audit record"
    if canonical_json(data) != body:
        return "stored text was altered"
    if data["seq"] != seq:
        return f"claims to be record {data['seq']}"
    if data["prev_hash"] != previous:
        return "does not link to the record before it"
    if data["hash"] != stored_hash or record_hash(data) != stored_hash:
        return "content does not match its hash"
    return None


def _session_of(body: str) -> str | None:
    session = json.loads(body)["call"]["session_id"]
    return str(session)
