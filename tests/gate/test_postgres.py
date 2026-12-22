"""Locking on Postgres, in a temporary database. Skipped if no server answers."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from gate.audit import AuditLog
from gate.public.budget import Budget
from gate.public.sandbox import ErpAdmin, Sandbox
from gate.public.settings import Settings
from gate.public.tables import metadata
from gate.service import ApprovalResolved, Gate
from gate.storage import open_database
from gate.verifier import GateMode
from shared.contracts import ApprovalAction, InvoiceStatus
from shared.llm import BudgetExceeded
from tests.gate.conftest import pay
from tests.gate.fake_erp import FakeErp
from tests.gate.test_audit import append

pytestmark = pytest.mark.docker

SERVER = (
    os.environ.get("TEST_POSTGRES_URL")
    or "postgresql+psycopg://chillbill:chillbill@localhost:55432/chillbill"
)


@pytest.fixture
def postgres() -> Iterator[Engine]:
    admin = create_engine(
        SERVER, isolation_level="AUTOCOMMIT", connect_args={"connect_timeout": 5}
    )
    name = f"gate_test_{uuid.uuid4().hex[:12]}"
    try:
        with admin.connect() as conn:
            conn.execute(text(f"CREATE DATABASE {name}"))
    except OperationalError:
        pytest.skip("no Postgres server")
    url = make_url(SERVER).set(database=name).render_as_string(hide_password=False)
    engine = open_database(url)
    yield engine
    engine.dispose()
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    admin.dispose()


def test_concurrent_appends(postgres: Engine) -> None:
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: append(postgres, f"s{n % 2}"), range(40)))
    log = AuditLog(postgres)
    for session in ("s0", "s1"):
        status = log.verify_chain(session)
        assert (status.valid, status.records) == (True, 20)


def test_two_gates_approve_once(postgres: Engine, fake_erp: FakeErp) -> None:
    gates = [Gate(postgres, fake_erp.adapter()) for _ in range(2)]
    fake_erp.state().invoices[0].status = InvoiceStatus.POSTED
    held = gates[0].write(pay(), GateMode.RULES_ONLY)

    def attempt(number: int) -> bool:
        action = ApprovalAction(resolved_by="anna")
        try:
            gates[number % 2].approve("default", held.approval_id or "", action)
        except ApprovalResolved:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(8))) == 1
    assert len(fake_erp.writes) == 1


def test_identical_holds_share_one_approval(
    postgres: Engine, fake_erp: FakeErp
) -> None:
    gates = [Gate(postgres, fake_erp.adapter()) for _ in range(2)]
    fake_erp.state().invoices[0].status = InvoiceStatus.POSTED

    def attempt(number: int) -> str | None:
        return gates[number % 2].write(pay(), GateMode.RULES_ONLY).approval_id

    with ThreadPoolExecutor(8) as pool:
        assert len(set(pool.map(attempt, range(16)))) == 1
    assert len(gates[0].list_approvals("default")) == 1


def test_the_budget_cap_holds_for_two_services(postgres: Engine) -> None:
    metadata.create_all(postgres)
    budgets = [Budget(postgres, Settings(call_cap=5)) for _ in range(2)]

    def attempt(number: int) -> bool:
        try:
            budgets[number % 2].guard()
        except BudgetExceeded:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(30))) == 5


def test_sandbox_cleanup(postgres: Engine) -> None:
    class Admin(ErpAdmin):
        def reset(self, session_id: str, setup: object) -> None: ...
        def drop(self, session_id: str) -> None: ...

    metadata.create_all(postgres)
    now = [1000.0]
    sandbox = Sandbox(postgres, Admin("http://erp"), Settings(), lambda: now[0])
    session = sandbox.create().session_id
    for name in (session, "default"):
        append(postgres, name)
    now[0] += 1800
    assert sandbox.clean() == [session]
    log = AuditLog(postgres)
    assert (len(log.records(session)), len(log.records("default"))) == (0, 1)
