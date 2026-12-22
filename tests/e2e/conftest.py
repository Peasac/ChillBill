"""One ERP and one gate for the whole run; each test uses its own session."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.e2e.support import (
    UI_SERVER,
    Service,
    Stack,
    erp_service,
    gate_service,
    running,
)


@pytest.fixture(scope="session")
def services(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Service, Service]]:
    folder = tmp_path_factory.mktemp("e2e")
    erp = erp_service(folder)
    gate = gate_service(folder, erp)
    with running(erp, gate):
        yield erp, gate


@pytest.fixture
def session_id() -> str:
    return f"e2e-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def stack(services: tuple[Service, Service], session_id: str) -> Stack:
    return Stack(*services, session_id)


@pytest.fixture
def own_gate(
    services: tuple[Service, Service], session_id: str, tmp_path: Path
) -> Iterator[Stack]:
    """A gate that the test may stop, in front of the shared ERP."""
    erp, _ = services
    gate = gate_service(tmp_path, erp)
    with running(gate):
        yield Stack(erp, gate, session_id)


@pytest.fixture(scope="session")
def ui(
    services: tuple[Service, Service], tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Service]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed")
    if not UI_SERVER.exists():
        pytest.skip(f"no UI build at {UI_SERVER}: cd ui && npm ci && npm run build")
    env = {
        "GATE_URL": services[1].url,
        "HOSTNAME": "127.0.0.1",
        "NODE_ENV": "production",
    }
    app = Service("ui", [node, str(UI_SERVER)], env, tmp_path_factory.mktemp("ui"))
    with running(app):
        yield app
