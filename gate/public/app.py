"""The public service: the gate's application behind ``Access``, plus a few routes."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from gate.app import DEFAULT_DATABASE_URL, DEFAULT_ERP_URL, create_app
from gate.erp import HttpErp
from gate.public.access import Access
from gate.public.budget import Budget
from gate.public.demo import Demo, DemoRefused
from gate.public.limits import RateLimiter
from gate.public.sandbox import PREFIX, ErpAdmin, Sandbox, SandboxEnded, SandboxFull
from gate.public.settings import Settings
from gate.public.tables import metadata
from gate.storage import open_database
from gate.verifier import LlmFactory
from shared.contracts import SESSION_HEADER, Contract
from shared.llm import get_client, set_budget_hooks

logger = logging.getLogger(__name__)

CLEAN_EVERY_S = 30.0

SessionId = Annotated[str, Header(alias=SESSION_HEADER)]


class DemoRequest(Contract):
    """Body of ``POST /demo``."""

    example: str


def create_public_app(
    settings: Settings | None = None,
    *,
    database_url: str | None = None,
    erp_url: str | None = None,
    llm_factory: LlmFactory = get_client,
) -> Access:
    """Build the service. Refuses with ``SettingsError`` if it would be unsafe."""
    settings = settings or Settings.from_env()
    database_url = (
        database_url or os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL
    )
    erp_url = erp_url or os.environ.get("ERP_URL") or DEFAULT_ERP_URL
    inner = create_app(
        database_url=database_url, erp=HttpErp(erp_url), llm_factory=llm_factory
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = open_database(database_url)
        metadata.create_all(engine)
        budget = app.state.budget = Budget(engine, settings)
        set_budget_hooks(budget.guard, budget.on_usage)
        cleaner: asyncio.Task[None] | None = None
        try:
            if settings.sandbox:
                erp = ErpAdmin(erp_url)
                sandbox = Sandbox(engine, erp, settings)
                demo = Demo(engine, erp, sandbox, budget, settings, llm_factory)
                app.state.sandbox = access.sandbox = sandbox
                app.state.demo = access.demo = demo
                cleaner = asyncio.create_task(_keep_clean(sandbox, demo))
            async with inner.router.lifespan_context(inner):
                yield
        finally:
            if cleaner is not None:
                cleaner.cancel()
                with suppress(asyncio.CancelledError):
                    await cleaner
            if access.demo is not None:
                await access.demo.stop()
            set_budget_hooks(None, None)
            engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    _add_routes(app, settings)
    app.mount("/", inner)
    access = Access(app, settings)
    return access


async def _keep_clean(sandbox: Sandbox, demo: Demo) -> None:
    while True:
        try:
            demo.forget(await asyncio.to_thread(sandbox.clean))
        except Exception:
            logger.exception("sandbox clean-up failed")
        await asyncio.sleep(CLEAN_EVERY_S)


def _refusal(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code}, status)


def _add_routes(app: FastAPI, settings: Settings) -> None:
    @app.get("/budget")
    def budget(request: Request) -> dict[str, Any]:
        """Report today's LLM use and its caps."""
        status: dict[str, Any] = request.app.state.budget.status()
        return status

    # Counted here and not in the UI, which knows neither other clients nor IPv6 blocks.
    login_limit = RateLimiter(5, 15 * 60)
    all_logins = RateLimiter(300, 3600)

    @app.post("/login-attempts")
    def login_attempt(request: Request) -> Any:
        """Count one password attempt, or refuse it. The UI asks before it compares."""
        client = getattr(request.state, "client", "unknown")
        if login_limit.allow(client) and all_logins.allow("all"):
            return {"allowed": True}
        return _refusal(429, "login_limited", "Too many attempts. Wait 15 minutes.")

    if not settings.sandbox:
        return
    sandbox_limit = RateLimiter(settings.sandbox_per_hour, 3600)
    demo_limit = RateLimiter(settings.demo_per_hour, 3600)

    def limited(request: Request, limit: RateLimiter) -> JSONResponse | None:
        if limit.allow(request.state.client):
            return None
        return _refusal(429, "rate_limited", "Too many requests. Try again later.")

    @app.post("/sandbox")
    def start(request: Request) -> Any:
        """Start a sandbox session."""
        if refusal := limited(request, sandbox_limit):
            return refusal
        try:
            created = request.app.state.sandbox.create()
        except SandboxFull:
            return _refusal(503, "sandbox_full", "Every sandbox is in use.")
        except Exception:
            logger.exception("a sandbox could not be started")
            return _refusal(503, "sandbox_failed", "The sandbox could not be started.")
        return created._asdict()

    @app.delete("/sandbox")
    def end(request: Request, session: SessionId) -> dict[str, bool]:
        """End a sandbox session now."""
        request.app.state.sandbox.end(session)
        return {"ended": True}

    @app.get("/demo")
    def demo(request: Request, session: SessionId) -> dict[str, Any]:
        """Return the examples and the session's latest run."""
        demo: Demo = request.app.state.demo
        run = demo.latest(session)
        return {
            "examples": [
                example.model_dump(include={"id", "title", "description", "prompt"})
                for example in demo.examples.values()
            ],
            "run": None if run is None else run.model_dump(mode="json"),
            "budget_exhausted": request.app.state.budget.status()["exhausted"],
        }

    @app.post("/demo", status_code=202)
    async def run(request: Request, body: DemoRequest, session: SessionId) -> Any:
        """Start a run in a sandbox session."""
        if not session.startswith(PREFIX):
            return _refusal(403, "not_a_sandbox", "The demo needs a sandbox session.")
        demo: Demo = request.app.state.demo
        try:
            await asyncio.to_thread(demo.check, body.example)
            if refusal := limited(request, demo_limit):
                return refusal
            started = await demo.start(session, body.example)
        except DemoRefused as exc:
            return _refusal(exc.status, exc.reason, str(exc))
        except SandboxEnded:
            return _refusal(410, "sandbox_ended", "This sandbox has ended.")
        return started.model_dump(mode="json")
