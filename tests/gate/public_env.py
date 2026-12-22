"""The public service on a real port, in front of the real ``erp_mock`` on SQLite."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from erp_mock.app import create_app as create_erp
from gate.public.access import CLIENT_HEADER, SERVICE_HEADER, Access
from gate.public.app import create_public_app
from gate.public.settings import Settings
from shared.contracts import SESSION_HEADER
from shared.llm import FakeLLM, LLMClient
from tests.gate.conftest import ALLOW

TOKEN = "service-token-" + "s" * 32
AGENT_TOKEN = "agent-token-" + "a" * 32
ACCEPT = [("Accept", "application/json, text/event-stream")]


def settings(**changes: Any) -> Settings:
    base: dict[str, Any] = {
        "service_token": TOKEN,
        "agent_token": AGENT_TOKEN,
        "sandbox": True,
        "client_ip_header": "x-real-ip",
        "sandbox_per_hour": 100,
    }
    return Settings(**{**base, **changes})


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@contextmanager
def serve(app: Any, port: int) -> Iterator[str]:
    config = uvicorn.Config(app, port=port, log_level="warning", proxy_headers=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run)
    thread.start()
    deadline = time.monotonic() + 60
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(30)


class Service:
    """The running service, called as the UI, as an agent or as a stranger."""

    def __init__(self, url: str, erp: str, app: Access) -> None:
        self.url, self.erp, self.app = url, erp, app
        self.http = httpx.Client(base_url=url, timeout=60)

    def ui(
        self, method: str, path: str, session: str = "", ip: str = "1.1.1.1", **kw: Any
    ) -> httpx.Response:
        headers = {SERVICE_HEADER: TOKEN, CLIENT_HEADER: ip}
        if session:
            headers[SESSION_HEADER] = session
        return self.http.request(method, path, headers=headers, **kw)

    def new_session(self) -> str:
        reply = self.ui("POST", "/sandbox")
        assert reply.status_code == 200, reply.text
        session: str = reply.json()["session_id"]
        return session

    def tool(
        self,
        name: str,
        args: dict[str, Any],
        headers: dict[str, str],
        path: str = "/mcp",
    ) -> httpx.Response:
        return self.http.post(
            path, json=tool_call(name, args), headers=[*ACCEPT, *headers.items()]
        )

    def commits(self, session: str) -> list[dict[str, Any]]:
        reply = httpx.get(
            f"{self.erp}/admin/snapshot", headers={SESSION_HEADER: session}
        )
        commits: list[dict[str, Any]] = reply.json()["commits"]
        return commits


def tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    params = {"name": name, "arguments": args}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


def structured(reply: httpx.Response) -> dict[str, Any]:
    assert reply.status_code == 200, reply.text
    content: dict[str, Any] = reply.json()["result"]["structuredContent"]
    return content


def verifier(role: str) -> LLMClient:
    return FakeLLM([ALLOW] * 50)


@contextmanager
def run_service(
    tmp_path: Path, config: Settings, llm_factory: Callable[..., LLMClient] = verifier
) -> Iterator[Service]:
    erp_app = create_erp(f"sqlite:///{(tmp_path / 'erp.db').as_posix()}")
    port = free_port()
    config = Settings(**{**config.__dict__, "port": port})
    with serve(erp_app, free_port()) as erp:
        app = create_public_app(
            config,
            database_url=f"sqlite:///{(tmp_path / 'gate.db').as_posix()}",
            erp_url=erp,
            llm_factory=llm_factory,
        )
        with serve(app, port) as url:
            service = Service(url, erp, app)
            try:
                yield service
            finally:
                service.http.close()
