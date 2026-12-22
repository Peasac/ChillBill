"""Decides who may call what, before the gate sees a request.

=====================  =========================================================
``/health``            anyone
``/mcp``               the holder of the agent token, or whoever names a live
                       sandbox session, whose ID cannot be guessed
``/demo/mcp/<token>``  the clerk of a running demo
everything else        the UI, which holds the service token
=====================  =========================================================

So an agent can propose writes but never approve them. Without a service token nothing
is restricted, as in development.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gate.public.demo import PATH as DEMO_PATH
from gate.public.demo import Demo, complete_step
from gate.public.limits import RateLimiter, client_key
from gate.public.sandbox import PREFIX, Sandbox, SandboxEnded
from gate.public.settings import Settings
from shared.contracts import READ_TOOLS, SESSION_HEADER

logger = logging.getLogger(__name__)

SERVICE_HEADER = "X-Service-Token"
CLIENT_HEADER = "X-Client-Ip"
"""The visitor's address as the UI saw it. Believed only with the service token."""

MAX_MCP_BODY = 256 * 1024
BODY_TIMEOUT_S = 10.0
_SESSION = SESSION_HEADER.lower().encode()


class _Refused(Exception):
    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status, self.reason = status, reason


class Access:
    """ASGI middleware around the whole service. ``sandbox`` and ``demo`` start late."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self._app = app
        self._settings = settings
        self._mcp_limit = RateLimiter(settings.mcp_per_minute, 60)
        self._write_limit = RateLimiter(settings.mcp_writes_per_hour, 3600)
        self._log_salt = secrets.token_bytes(16)
        self.sandbox: Sandbox | None = None
        self.demo: Demo | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve, refuse and log one request."""
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        started = time.perf_counter()
        status = 500

        async def watched(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self._route(scope, receive, watched)
        except _Refused as exc:
            body = {"detail": str(exc), "code": exc.reason}
            await JSONResponse(body, exc.status)(scope, receive, watched)
        finally:
            self._log(scope, status, started)

    async def _route(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if path == "/health":
            await self._app(scope, receive, send)
        elif path.startswith(DEMO_PATH):
            await self._serve_clerk(path.removeprefix(DEMO_PATH), scope, receive, send)
        elif self._settings.service_token is None:
            await self._app(scope, receive, send)
        elif path in ("/mcp", "/mcp/"):
            await self._serve_agent(scope, receive, send)
        else:
            self._check_ui(scope)
            async with _Using(self._hold(scope)):
                await self._app(scope, receive, send)

    # -------------------------------------------------------------------- Callers

    def _check_ui(self, scope: Scope) -> None:
        if not _same(_header(scope, SERVICE_HEADER), self._settings.service_token):
            raise _Refused(401, "unauthorized", "Only the ChillBill UI may call this.")
        scope.setdefault("state", {})["client"] = client_key(
            _header(scope, CLIENT_HEADER)
        )

    def _client(self, scope: Scope) -> str:
        """Identify a caller that is not the UI.

        A forwarded address counts only from the header named in the settings, which
        the hosting proxy must overwrite. ``X-Forwarded-For`` is never read by default.
        """
        name = self._settings.client_ip_header
        if name is not None:
            return client_key(_header(scope, name))
        peer = scope.get("client")
        return client_key(peer[0] if peer else None)

    def _hold(self, scope: Scope) -> AbstractContextManager[None]:
        """Check the session header, and keep a sandbox session from expiring."""
        session = _header(scope, SESSION_HEADER, required_once=True) or ""
        if not session.startswith(PREFIX):
            return nullcontext()
        if self.sandbox is None:
            raise _Refused(410, "sandbox_ended", "There is no sandbox here.")
        return self.sandbox.using(session)

    async def _serve_agent(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["method"] != "POST":
            raise _Refused(405, "method", "MCP accepts POST only.")
        given = _header(scope, "Authorization") or ""
        scheme, _, token = given.partition(" ")
        trusted = scheme.lower() == "bearer" and _same(
            token, self._settings.agent_token
        )
        client = self._client(scope)
        if not trusted and not self._mcp_limit.allow(client):
            raise _Refused(429, "rate_limited", "Too many requests. Wait a minute.")
        hold = self._hold(scope)
        if not trusted and isinstance(hold, nullcontext):
            raise _Refused(
                401,
                "unauthorized",
                f"Send the agent token, or a live sandbox session in {SESSION_HEADER}.",
            )
        # Read first: a slow sender must not keep an ended sandbox alive.
        body, request = await _read_json(receive)
        async with _Using(hold):
            writes = _is_write(request)
            if writes and not trusted and not self._write_limit.allow(client):
                raise _Refused(429, "rate_limited", "Too many writes. Wait an hour.")
            await self._app(_with_length(scope, body), _replay(body, receive), send)

    async def _serve_clerk(
        self, token: str, scope: Scope, receive: Receive, send: Send
    ) -> None:
        session = self.demo.session_of(token) if self.demo else None
        if self.demo is None or session is None:
            raise _Refused(404, "not_found", "Not Found")
        if scope["method"] != "POST":
            raise _Refused(405, "method", "MCP accepts POST only.")
        body, request = await _read_json(receive)
        step = self.demo.record(token, request)
        answer = bytearray()

        async def copied(message: Message) -> None:
            if step is not None and message["type"] == "http.response.body":
                answer.extend(message.get("body", b""))
            await send(message)

        inner = _with_length(scope, body)
        inner["path"], inner["raw_path"] = "/mcp", b"/mcp"
        # The run decides the session, whatever the request says.
        inner["headers"] = [
            *(h for h in inner["headers"] if h[0].lower() != _SESSION),
            (_SESSION, session.encode()),
        ]
        try:
            await self._app(inner, _replay(body, receive), copied)
        finally:
            if step is not None:
                complete_step(step, bytes(answer))

    # ------------------------------------------------------------------------ Log

    def _log(self, scope: Scope, status: int, started: float) -> None:
        path = scope["path"]
        if path == "/health":
            return
        if path.startswith(DEMO_PATH):
            path = DEMO_PATH
        fields = {
            "method": scope["method"],
            "path": path[:200],
            "status": status,
            "ms": round((time.perf_counter() - started) * 1000, 1),
            # A sandbox session ID is a credential, so only a keyed digest is logged.
            "session": self._digest(_header(scope, SESSION_HEADER) or "default"),
        }
        logger.info("request", extra={"fields": fields})

    def _digest(self, value: str) -> str:
        return hmac.new(self._log_salt, value.encode(), hashlib.sha256).hexdigest()[:12]


class _Using:
    """Enter a session hold off the event loop, since it may query the database."""

    def __init__(self, hold: AbstractContextManager[None]) -> None:
        self._hold = hold

    async def __aenter__(self) -> None:
        try:
            await run_in_threadpool(self._hold.__enter__)
        except SandboxEnded:
            message = "This sandbox has ended. Start a new one."
            raise _Refused(410, "sandbox_ended", message) from None

    async def __aexit__(self, *exc: object) -> None:
        self._hold.__exit__(None, None, None)


def _header(scope: Scope, name: str, *, required_once: bool = False) -> str | None:
    """Return a header, or None if it is absent or was sent more than once."""
    wanted = name.lower().encode()
    found = [value for key, value in scope["headers"] if key.lower() == wanted]
    if required_once and len(found) > 1:
        raise _Refused(400, "invalid", f"{name} was sent more than once")
    return found[0].decode("latin-1") if len(found) == 1 else None


def _same(given: str | None, expected: str | None) -> bool:
    if given is None or expected is None:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


async def _read_json(receive: Receive) -> tuple[bytes, Any]:
    """Read a whole request, limited in size and time, and write it anew.

    What is checked here is then exactly what the gate reads: JSON allows a key twice,
    and two parsers may pick different ones.
    """
    body = bytearray()
    more = True
    try:
        async with asyncio.timeout(BODY_TIMEOUT_S):
            while more:
                message = await receive()
                if message["type"] == "http.disconnect":
                    raise _Refused(400, "invalid", "The request was incomplete.")
                body.extend(message.get("body", b""))
                if len(body) > MAX_MCP_BODY:
                    raise _Refused(413, "invalid", "The request is too large.")
                more = message.get("more_body", False)
    except TimeoutError:
        raise _Refused(408, "invalid", "The request took too long.") from None
    try:
        request = json.loads(bytes(body))
    except (ValueError, RecursionError):
        raise _Refused(400, "invalid", "The request is not JSON.") from None
    if not isinstance(request, dict):
        # A batch would count as one request against the limits.
        raise _Refused(400, "invalid", "Send one JSON-RPC message at a time.")
    return json.dumps(request).encode(), request


def _is_write(request: dict[str, Any]) -> bool:
    params = request.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    is_read = isinstance(name, str) and name in READ_TOOLS
    return request.get("method") == "tools/call" and not is_read


def _with_length(scope: Scope, body: bytes) -> Scope:
    headers = [
        (key, value)
        for key, value in scope["headers"]
        if key.lower() not in (b"content-length", b"transfer-encoding")
    ]
    length = (b"content-length", str(len(body)).encode())
    return {**scope, "headers": [*headers, length]}


def _replay(body: bytes, receive: Receive) -> Receive:
    """Serve ``body`` once, then whatever really comes, such as a disconnect."""
    sent = False

    async def again() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return again
