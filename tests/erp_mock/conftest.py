"""One real server on SQLite for the whole run; each test uses its own ERP session."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from itertools import count
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from erp_mock.app import create_app
from erp_mock.store import ErpStore
from shared.contracts import SESSION_HEADER

McpFactory = Callable[[str], Client[StreamableHttpTransport]]

_session_numbers = count(1)


@pytest.fixture(scope="session")
def base_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    path = tmp_path_factory.mktemp("erp") / "erp.db"
    app = create_app(f"sqlite:///{path.as_posix()}")
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while not server.started:
        assert thread.is_alive(), "server failed to start"
        assert time.monotonic() < deadline, "server did not start in time"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=30)


@pytest.fixture
def session() -> str:
    return f"test-{next(_session_numbers)}"


@pytest.fixture
def http(base_url: str, session: str) -> Iterator[httpx.Client]:
    headers = {SESSION_HEADER: session}
    with httpx.Client(base_url=base_url, headers=headers, timeout=60) as client:
        yield client


@pytest.fixture
def mcp_for(base_url: str) -> McpFactory:
    def connect(session_id: str) -> Client[StreamableHttpTransport]:
        transport = StreamableHttpTransport(
            f"{base_url}/mcp", headers={SESSION_HEADER: session_id}
        )
        return Client(transport)

    return connect


@pytest.fixture(params=["file", "memory"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[ErpStore]:
    path = (tmp_path / "store.db").as_posix()
    erp = ErpStore("sqlite://" if request.param == "memory" else f"sqlite:///{path}")
    yield erp
    erp.close()
