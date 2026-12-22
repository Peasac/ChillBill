from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.agents.fake_erp import FakeErp, FakeSession, serve


@pytest.fixture(scope="session")
def fake_server() -> Iterator[FakeErp]:
    erp = FakeErp()
    with serve(erp.app()) as base:
        erp.url = f"{base}/mcp"
        yield erp


@pytest.fixture
def session_id(request: pytest.FixtureRequest) -> str:
    return f"test-{abs(hash(request.node.nodeid))}"


@pytest.fixture
def erp(fake_server: FakeErp, session_id: str) -> FakeSession:
    fake_server.sessions[session_id] = FakeSession()
    return fake_server.sessions[session_id]
