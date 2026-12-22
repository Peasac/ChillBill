"""Sandbox sessions: isolation, expiry and clean-up."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, func, select

from gate.public.sandbox import PREFIX, Sandbox, SandboxEnded, SandboxFull
from gate.public.settings import Settings
from gate.public.tables import metadata, sandbox_sessions
from gate.storage import approvals, audit_heads, audit_records
from gate.verifier import GateMode
from tests.gate.conftest import GateMaker, pay, post
from tests.gate.public_env import run_service, settings, structured


class FakeAdmin:
    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self.down = False

    def reset(self, session_id: str, setup: dict[str, Any]) -> None:
        if self.down:
            raise RuntimeError("down")
        self.sessions.add(session_id)

    def drop(self, session_id: str) -> None:
        if self.down:
            raise RuntimeError("down")
        self.sessions.discard(session_id)


class Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def admin() -> FakeAdmin:
    return FakeAdmin()


@pytest.fixture
def sandbox(engine: Engine, admin: FakeAdmin, clock: Clock) -> Sandbox:
    return make(engine, admin, clock)


def make(engine: Engine, admin: FakeAdmin, clock: Clock, **changes: Any) -> Sandbox:
    metadata.create_all(engine)
    return Sandbox(engine, admin, Settings(**changes), clock)  # type: ignore[arg-type]


def rows(engine: Engine, session_id: str) -> list[int]:
    with engine.begin() as conn:
        return [
            conn.execute(
                select(func.count())
                .select_from(table)
                .where(table.c.session_id == session_id)
            ).scalar_one()
            for table in (approvals, audit_records, audit_heads, sandbox_sessions)
        ]


def test_ids_are_long_random_and_new(sandbox: Sandbox) -> None:
    ids = {sandbox.create().session_id for _ in range(20)}
    assert len(ids) == 20
    assert all(i.startswith(PREFIX) and len(i) == len(PREFIX) + 43 for i in ids)


def test_a_session_lives_for_thirty_minutes(sandbox: Sandbox, clock: Clock) -> None:
    session = sandbox.create()
    assert session.expires_at == clock.now + 1800
    clock.now += 1799
    with sandbox.using(session.session_id):
        pass
    clock.now += 1
    with pytest.raises(SandboxEnded), sandbox.using(session.session_id):
        pass


def test_cleanup_removes_expired_sandboxes_and_nothing_else(
    sandbox: Sandbox,
    engine: Engine,
    admin: FakeAdmin,
    clock: Clock,
    make_gate: GateMaker,
) -> None:
    old = sandbox.create().session_id
    clock.now += 1000
    young = sandbox.create().session_id
    gate = make_gate()
    # The third only looks like a sandbox session; the sandbox did not create it.
    others = ["default", "eval-1", f"{PREFIX}not-ours", young]
    for session in [old, *others]:
        gate.write(post(session), GateMode.RULES_ONLY)
        gate.write(pay(session), GateMode.RULES_ONLY)
    admin.sessions |= set(others)
    before = {session: rows(engine, session) for session in others}
    assert rows(engine, old) == [1, 3, 1, 1]

    clock.now += 900
    assert sandbox.clean() == [old]
    assert rows(engine, old) == [0, 0, 0, 0]
    assert {session: rows(engine, session) for session in others} == before
    assert admin.sessions == set(others)
    assert gate.audit.verify_chain("default").valid
    assert sandbox.clean() == []


def test_a_session_in_use_is_cleaned_up_later(sandbox: Sandbox, clock: Clock) -> None:
    session = sandbox.create().session_id
    with sandbox.using(session):
        clock.now += 2000
        assert sandbox.clean() == []
    assert sandbox.clean() == [session]


def test_the_number_of_sessions_is_capped(
    engine: Engine, admin: FakeAdmin, clock: Clock
) -> None:
    sandbox = make(engine, admin, clock, sandbox_max=2)
    first = sandbox.create().session_id
    sandbox.create()
    with pytest.raises(SandboxFull):
        sandbox.create()
    sandbox.end(first)
    with pytest.raises(SandboxFull):
        sandbox.create()
    sandbox.clean()
    sandbox.create()


def test_sessions_survive_a_restart(
    sandbox: Sandbox, engine: Engine, admin: FakeAdmin, clock: Clock
) -> None:
    session = sandbox.create().session_id
    restarted = make(engine, admin, clock)
    late = sandbox.create().session_id  # By the old process, during a deployment.
    for known in (session, late):
        with restarted.using(known):
            pass
    clock.now += 2000
    assert sorted(restarted.clean()) == sorted([session, late])


def test_an_erp_failure_leaves_nothing_behind(
    sandbox: Sandbox, engine: Engine, admin: FakeAdmin, clock: Clock
) -> None:
    session = sandbox.create().session_id
    admin.down = True
    with pytest.raises(RuntimeError):
        sandbox.create()
    clock.now += 2000
    assert sandbox.clean() == []
    assert rows(engine, session)[3] == 1
    admin.down = False
    assert len(sandbox.clean()) == 2
    with engine.begin() as conn:
        assert conn.execute(select(sandbox_sessions)).all() == []


def test_visitors_are_isolated_and_can_end_their_session(tmp_path: Path) -> None:
    block = ("block_invoice", {"invoice_id": "INV-00001", "reason": "test"})
    with run_service(tmp_path, settings()) as service:
        mine, other = service.new_session(), service.new_session()
        done = structured(service.tool(*block, {"X-Session-Id": mine}))
        assert done["status"] == "EXECUTED"
        assert len(service.commits(mine)) == 1
        assert service.commits(other) == []
        assert service.ui("GET", "/audit", other).json() == []
        assert len(service.ui("GET", "/audit", mine).json()) == 2

        assert service.ui("DELETE", "/sandbox", mine).status_code == 200
        assert service.ui("GET", "/audit", mine).status_code == 410
        assert service.tool(*block, {"X-Session-Id": mine}).status_code == 410
        assert service.ui("GET", "/audit", other).status_code == 200
