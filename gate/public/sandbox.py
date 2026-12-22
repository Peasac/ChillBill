"""Sandbox sessions: one isolated, seeded ERP session per visitor, for a short time.

This process keeps the live sessions in memory, and the table lets a restart find them
again. Nothing queries the database while no session exists, so Neon can sleep.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple

import httpx
from sqlalchemy import Engine, delete, insert, select, update

from gate.public.settings import Settings
from gate.public.tables import sandbox_sessions
from gate.storage import approvals, audit_heads, audit_records
from shared.contracts import SESSION_HEADER

logger = logging.getLogger(__name__)

PREFIX = "sbx-"
"""Reserved: a session with this prefix is usable only while the sandbox knows it."""


class SandboxFull(Exception):
    """The maximum number of sessions exists already."""


class SandboxEnded(Exception):
    """The session has expired or never existed."""


class SandboxSession(NamedTuple):
    """A new session and when it ends, in seconds since 1970."""

    session_id: str
    expires_at: int


class ErpAdmin:
    """The ERP's admin endpoints, which the gate itself never uses."""

    def __init__(self, base_url: str, client: httpx.Client | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._http = client or httpx.Client(timeout=30.0)

    def reset(self, session_id: str, setup: dict[str, Any]) -> None:
        """Fill the session with seeded data."""
        reply = self._http.post(
            f"{self._base}/admin/reset",
            json=setup,
            headers={SESSION_HEADER: session_id},
        )
        reply.raise_for_status()

    def drop(self, session_id: str) -> None:
        """Delete the session."""
        reply = self._http.delete(
            f"{self._base}/admin/session", headers={SESSION_HEADER: session_id}
        )
        reply.raise_for_status()


class Sandbox:
    """Creates, checks and removes sandbox sessions."""

    def __init__(
        self,
        engine: Engine,
        erp: ErpAdmin,
        settings: Settings,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._engine = engine
        self._erp = erp
        self._lifetime = settings.sandbox_minutes * 60
        self._max = settings.sandbox_max
        self._clock = clock
        self._lock = threading.Lock()
        self._busy: Counter[str] = Counter()
        with engine.begin() as conn:
            rows = conn.execute(select(sandbox_sessions)).all()
        self._expiry: dict[str, int] = {r.session_id: r.expires_at for r in rows}

    def create(self) -> SandboxSession:
        """Start a seeded session under an ID nobody can guess.

        Raises:
            SandboxFull: if the maximum number of sessions exists, counting expired
                ones that are not cleaned up yet.
        """
        session_id = PREFIX + secrets.token_urlsafe(32)
        expires_at = int(self._clock()) + self._lifetime
        with self._lock:
            if len(self._expiry) >= self._max:
                raise SandboxFull
            self._expiry[session_id] = expires_at
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    insert(sandbox_sessions).values(
                        session_id=session_id, expires_at=expires_at
                    )
                )
            self._erp.reset(session_id, {"seed": 0})
        except Exception:
            # Known to the table or not, the next clean-up removes what was created.
            with self._lock:
                self._expiry[session_id] = 0
            raise
        return SandboxSession(session_id, expires_at)

    def end(self, session_id: str) -> None:
        """Expire a session now. Its data goes with the next clean-up."""
        with self._engine.begin() as conn:
            conn.execute(
                update(sandbox_sessions)
                .where(sandbox_sessions.c.session_id == session_id)
                .values(expires_at=0)
            )
        with self._lock:
            if session_id in self._expiry:
                self._expiry[session_id] = 0

    @contextmanager
    def using(self, session_id: str) -> Iterator[None]:
        """Keep a live session from being cleaned up while a request works on it.

        Raises:
            SandboxEnded: if the session is not live.
        """
        with self._lock:
            known = session_id in self._expiry
        if not known:
            self._look_up(session_id)
        with self._lock:
            if self._expiry.get(session_id, 0) <= self._clock():
                raise SandboxEnded
            self._busy[session_id] += 1
        try:
            yield
        finally:
            with self._lock:
                self._busy[session_id] -= 1
                if self._busy[session_id] <= 0:
                    del self._busy[session_id]

    def _look_up(self, session_id: str) -> None:
        """Find a session that another process created, as during a deployment."""
        query = select(sandbox_sessions.c.expires_at).where(
            sandbox_sessions.c.session_id == session_id
        )
        with self._engine.begin() as conn:
            expires_at = conn.execute(query).scalar()
        if expires_at is not None:
            with self._lock:
                self._expiry.setdefault(session_id, expires_at)

    def clean(self) -> list[str]:
        """Delete everything that belongs to expired sessions, and return their IDs.

        A session still in use, or one the ERP could not drop, is left for next time.
        """
        now = self._clock()
        with self._lock:
            due = [
                session_id
                for session_id, expires_at in self._expiry.items()
                if expires_at <= now and not self._busy[session_id]
            ]
        done = []
        for session_id in due:
            try:
                self._remove(session_id)
            except Exception:
                logger.exception("a sandbox session could not be cleaned up")
                continue
            with self._lock:
                del self._expiry[session_id]
            done.append(session_id)
        return done

    def _remove(self, session_id: str) -> None:
        if not session_id.startswith(PREFIX):
            raise ValueError("not a sandbox session")
        self._erp.drop(session_id)
        with self._engine.begin() as conn:
            for table in (approvals, audit_records, audit_heads, sandbox_sessions):
                conn.execute(delete(table).where(table.c.session_id == session_id))
