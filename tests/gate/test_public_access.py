"""Who may call what, on a running server."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from gate.public import access
from gate.public.access import CLIENT_HEADER, SERVICE_HEADER
from tests.gate.public_env import (
    ACCEPT,
    AGENT_TOKEN,
    TOKEN,
    Service,
    run_service,
    settings,
    structured,
    tool_call,
)

AGENT = {"Authorization": f"Bearer {AGENT_TOKEN}"}
READ = ("get_invoice", {"invoice_id": "INV-00001"})
WRITE = ("block_invoice", {"invoice_id": "INV-00001", "reason": "test"})
JOURNAL = (
    "create_journal_entry",
    {
        "reference": "R-1",
        "description": "test",
        "lines": [
            {"gl_account": "400000", "debit": "10.00"},
            {"gl_account": "415000", "credit": "10.00"},
        ],
    },
)


@pytest.fixture(scope="module")
def service(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Service]:
    config = settings(mcp_per_minute=1000)
    with run_service(tmp_path_factory.mktemp("access"), config) as running:
        yield running


def test_health_is_open_and_unchanged(service: Service) -> None:
    reply = service.http.get("/health")
    assert (reply.status_code, reply.json()) == (200, {"status": "ok"})


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {SERVICE_HEADER: "wrong"},
        {SERVICE_HEADER: ""},
        {SERVICE_HEADER: AGENT_TOKEN},
        AGENT,
        {"Authorization": f"Bearer {TOKEN}"},
        {"X-Real-Ip": "127.0.0.1", "X-Forwarded-For": "127.0.0.1"},
    ],
)
def test_only_the_ui_reaches_approvals_audit_and_the_rest(
    service: Service, headers: dict[str, str]
) -> None:
    session = service.new_session()
    held = structured(service.tool(*JOURNAL, {"X-Session-Id": session}))
    approval = held["approval_id"]
    headers = {**headers, "X-Session-Id": session}
    body = {"resolved_by": "agent"}
    for method, path in [
        ("GET", "/approvals"),
        ("GET", f"/approvals/{approval}"),
        ("POST", f"/approvals/{approval}/approve"),
        ("POST", f"/approvals/{approval}/reject"),
        ("GET", "/audit"),
        ("GET", "/audit/verify"),
        ("GET", "/audit/export"),
        ("GET", "/metrics"),
        ("GET", "/budget"),
        ("GET", "/demo"),
        ("POST", "/demo"),
        ("POST", "/login-attempts"),
        ("POST", "/sandbox"),
        ("DELETE", "/sandbox"),
        ("GET", "/openapi.json"),
        ("GET", "/docs"),
        ("POST", f"//approvals/{approval}/approve"),
        ("POST", f"/%61pprovals/{approval}/approve"),
        ("POST", f"/mcp/%2e%2e/approvals/{approval}/approve"),
        ("POST", f"/health/%2e%2e/approvals/{approval}/approve"),
    ]:
        reply = service.http.request(method, path, headers=headers, json=body)
        assert reply.status_code == 401, (method, path)
    seen = service.ui("GET", f"/approvals/{approval}", session)
    assert seen.json()["status"] == "PENDING"
    done = service.ui("POST", f"/approvals/{approval}/approve", session, json=body)
    assert done.json()["outcome"]["status"] == "EXECUTED"


def test_a_service_token_sent_twice_is_not_accepted(service: Service) -> None:
    twice = [(SERVICE_HEADER, TOKEN), (SERVICE_HEADER, "x")]
    assert service.http.get("/audit", headers=twice).status_code == 401


def test_mcp_needs_a_live_sandbox_or_the_agent_token(service: Service) -> None:
    session = service.new_session()
    assert structured(service.tool(*READ, {"X-Session-Id": session}))
    strangers: list[dict[str, str]] = [
        {},
        {"X-Session-Id": "default"},
        {"X-Session-Id": "someone"},
        {"X-Session-Id": session.upper()},
        {"Authorization": "Bearer nope"},
        {"Authorization": AGENT_TOKEN},
        {SERVICE_HEADER: TOKEN},
    ]
    for headers in strangers:
        assert service.tool(*READ, headers).status_code == 401, headers
    assert structured(service.tool(*READ, AGENT))
    for guess in ("sbx-", "sbx-guess", session[:-1], session + "x"):
        named = {"X-Session-Id": guess}
        assert service.tool(*READ, named).status_code == 410, guess
        assert service.tool(*READ, {**named, **AGENT}).status_code == 410, guess
    assert service.ui("GET", "/approvals", "sbx-guess").status_code == 410


def test_two_session_headers_are_refused(service: Service) -> None:
    session = service.new_session()
    twice = [*ACCEPT, ("X-Session-Id", session), ("x-session-id", "default")]
    reply = service.http.post("/mcp", json=tool_call(*READ), headers=twice)
    assert reply.status_code == 400


def test_mcp_takes_one_small_json_message_by_post(service: Service) -> None:
    headers = dict([*ACCEPT, ("X-Session-Id", service.new_session())])
    post = service.http.post
    assert service.http.get("/mcp", headers=headers).status_code == 405
    batch = [tool_call(*READ)] * 2
    assert post("/mcp", json=batch, headers=headers).status_code == 400
    assert post("/mcp", content=b"{", headers=headers).status_code == 400
    deep = b"[" * 100_000
    assert post("/mcp", content=deep, headers=headers).status_code == 400
    odd = {**tool_call(*READ), "params": {"name": ["x"]}}
    assert post("/mcp", json=odd, headers=headers).status_code < 500
    large = {"x": "y" * 300_000}
    assert post("/mcp", json=large, headers=headers).status_code == 413
    chunks = (b"y" * 100_000 for _ in range(4))
    assert post("/mcp", content=chunks, headers=headers).status_code == 413


def test_a_slow_sender_is_cut_off_and_holds_no_sandbox(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(access, "BODY_TIMEOUT_S", 0.5)
    sandbox = service.app.sandbox
    assert sandbox is not None
    busy: list[int] = []

    def trickle() -> Iterator[bytes]:
        for _ in range(8):
            yield b" "
            time.sleep(0.2)
            busy.append(len(sandbox._busy))

    headers = dict([*ACCEPT, ("X-Session-Id", service.new_session())])
    try:
        status = service.http.post("/mcp", content=trickle(), headers=headers)
        assert status.status_code == 408
    except httpx.TransportError:
        pass  # The server may close the connection before the client reads the answer.
    assert busy and not any(busy)
    assert service.http.get("/health").status_code == 200


def test_limits_follow_the_proxy_header_not_x_forwarded_for(tmp_path: Path) -> None:
    with run_service(tmp_path, settings(mcp_per_minute=3)) as service:
        session = {"X-Session-Id": service.new_session()}

        def read(n: int, ip: str) -> int:
            headers = {
                **session,
                "X-Real-Ip": ip,
                "X-Forwarded-For": f"9.9.9.{n}",
                CLIENT_HEADER: f"8.8.8.{n}",
                "Forwarded": f"for=7.7.7.{n}",
            }
            return service.tool(*READ, headers).status_code

        assert [read(n, "5.5.5.5") for n in range(5)] == [200, 200, 200, 429, 429]
        assert read(9, "5.5.5.6") == 200
        # The operator's own agent is not limited.
        for _ in range(5):
            assert service.tool(*READ, AGENT).status_code == 200


def test_without_a_proxy_header_the_peer_address_counts(tmp_path: Path) -> None:
    config = settings(mcp_per_minute=2, client_ip_header=None)
    with run_service(tmp_path, config) as service:
        session = {"X-Session-Id": service.new_session()}
        codes = [
            service.tool(*READ, {**session, "X-Real-Ip": f"5.5.5.{n}"}).status_code
            for n in range(3)
        ]
        assert codes == [200, 200, 429]


def test_writes_have_a_limit_of_their_own(tmp_path: Path) -> None:
    with run_service(tmp_path, settings(mcp_writes_per_hour=1)) as service:
        first = {"X-Session-Id": service.new_session()}
        # A new session does not bring a new allowance.
        second = {"X-Session-Id": service.new_session()}
        assert service.tool(*WRITE, first).status_code == 200
        assert service.tool(*WRITE, second).status_code == 429
        assert service.tool(*READ, second).status_code == 200


def test_sandboxes_are_limited_per_visitor(tmp_path: Path) -> None:
    with run_service(tmp_path, settings(sandbox_per_hour=2)) as service:
        codes = [service.ui("POST", "/sandbox").status_code for _ in range(3)]
        assert codes == [200, 200, 429]
        assert service.ui("POST", "/sandbox", ip="2.2.2.2").status_code == 200


def test_login_attempts_are_limited_per_address(tmp_path: Path) -> None:
    with run_service(tmp_path, settings(sandbox=False)) as service:

        def attempt(ip: str) -> int:
            return service.ui("POST", "/login-attempts", ip=ip).status_code

        assert [attempt("6.6.6.6") for _ in range(6)] == [200] * 5 + [429]
        # One IPv6 customer has many addresses.
        codes = [attempt(f"2001:db8::{n}") for n in range(6)]
        assert codes == [200] * 5 + [429]
        assert attempt("6.6.6.7") == 200


def test_without_a_sandbox_its_sessions_and_routes_do_not_exist(
    tmp_path: Path,
) -> None:
    with run_service(tmp_path, settings(sandbox=False)) as service:
        assert service.ui("POST", "/sandbox").status_code == 404
        assert service.ui("GET", "/audit", "sbx-x").status_code == 410
        assert service.ui("GET", "/audit").json() == []
        assert service.tool(*READ, {"X-Session-Id": "sbx-x"}).status_code == 410
