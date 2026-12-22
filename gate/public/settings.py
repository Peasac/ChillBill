"""Deployment settings from the environment, checked before anything starts."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

MIN_SECRET_LENGTH = 32


class SettingsError(ValueError):
    """The deployment is misconfigured and must not start."""


@dataclass(frozen=True)
class Settings:
    """See ``deploy/README.md`` for the variable behind each field."""

    production: bool = False
    service_token: str | None = None
    agent_token: str | None = None
    client_ip_header: str | None = None
    sandbox: bool = False
    sandbox_minutes: int = 30
    sandbox_max: int = 50
    demo_concurrent: int = 2
    demo_timeout_s: int = 180
    budget_usd: Decimal | None = None
    call_cap: int | None = None
    price_in: Decimal = Decimal(0)
    price_out: Decimal = Decimal(0)
    mcp_per_minute: int = 60
    mcp_writes_per_hour: int = 30
    demo_per_hour: int = 10
    sandbox_per_hour: int = 6
    json_logs: bool = False
    port: int = 8000

    @property
    def enabled(self) -> bool:
        """True if any protection is switched on."""
        return (
            self.production
            or self.sandbox
            or self.json_logs
            or any(
                value is not None
                for value in (
                    self.service_token,
                    self.agent_token,
                    self.budget_usd,
                    self.call_cap,
                )
            )
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Read and check the settings.

        Raises:
            SettingsError: naming every problem, never a value.
        """
        env = os.environ if env is None else env
        problems: list[str] = []

        def text(name: str) -> str | None:
            return (env.get(name) or "").strip() or None

        def number(name: str) -> Decimal | None:
            raw = text(name)
            if raw is None:
                return None
            try:
                value = Decimal(raw)
            except InvalidOperation:
                value = Decimal(-1)
            if not value.is_finite() or value < 0:
                problems.append(f"{name} must be a number of at least 0")
                return None
            return value

        def whole(name: str, default: int) -> int:
            value = number(name)
            if value is None:
                return default
            if value != int(value) or value < 1:
                problems.append(f"{name} must be a whole number of at least 1")
                return default
            return int(value)

        cap = number("LLM_DAILY_CALL_CAP")
        if cap is not None and cap != int(cap):
            problems.append("LLM_DAILY_CALL_CAP must be a whole number")
        app_env = text("APP_ENV")
        if app_env not in (None, "production", "development"):
            problems.append("APP_ENV must be production or development")
        log_format = text("LOG_FORMAT")
        if log_format not in (None, "json", "text"):
            problems.append("LOG_FORMAT must be json or text")
        production = app_env == "production"
        base = cls()
        settings = cls(
            production=production,
            service_token=text("GATE_SERVICE_TOKEN"),
            agent_token=text("GATE_AGENT_TOKEN"),
            client_ip_header=(text("CLIENT_IP_HEADER") or "").lower() or None,
            sandbox=text("SANDBOX_MODE") == "1",
            sandbox_minutes=whole("SANDBOX_MINUTES", base.sandbox_minutes),
            sandbox_max=whole("SANDBOX_MAX_SESSIONS", base.sandbox_max),
            demo_concurrent=whole("DEMO_MAX_CONCURRENT", base.demo_concurrent),
            demo_timeout_s=whole("DEMO_TIMEOUT_S", base.demo_timeout_s),
            budget_usd=number("LLM_DAILY_BUDGET_USD"),
            call_cap=None if cap is None else int(cap),
            price_in=number("LLM_PRICE_IN_PER_M") or Decimal(0),
            price_out=number("LLM_PRICE_OUT_PER_M") or Decimal(0),
            mcp_per_minute=whole("RATE_MCP_PER_MINUTE", base.mcp_per_minute),
            mcp_writes_per_hour=whole(
                "RATE_MCP_WRITES_PER_HOUR", base.mcp_writes_per_hour
            ),
            demo_per_hour=whole("RATE_DEMO_PER_HOUR", base.demo_per_hour),
            sandbox_per_hour=whole("RATE_SANDBOX_PER_HOUR", base.sandbox_per_hour),
            json_logs=log_format == "json" or (production and log_format is None),
            port=whole("PORT", base.port),
        )
        problems += settings._conflicts(env)
        if problems:
            raise SettingsError("; ".join(problems))
        return settings

    def _conflicts(self, env: Mapping[str, str]) -> list[str]:
        problems = []
        for name, token in (
            ("GATE_SERVICE_TOKEN", self.service_token),
            ("GATE_AGENT_TOKEN", self.agent_token),
        ):
            if token is not None and len(token) < MIN_SECRET_LENGTH:
                problems.append(f"{name} needs {MIN_SECRET_LENGTH} characters or more")
        if self.service_token is None:
            if self.production:
                problems.append("production needs GATE_SERVICE_TOKEN")
            elif self.sandbox or self.agent_token:
                problems.append(
                    "SANDBOX_MODE and GATE_AGENT_TOKEN need GATE_SERVICE_TOKEN"
                )
        elif self.service_token == self.agent_token:
            problems.append("an agent must not hold the token that can approve")
        priced = self.price_in > 0 < self.price_out
        if self.budget_usd and not priced:
            # Every call would count as free, so the budget would never run out.
            problems.append(
                "LLM_DAILY_BUDGET_USD needs LLM_PRICE_IN_PER_M and "
                "LLM_PRICE_OUT_PER_M above 0"
            )
        if not self.production:
            return problems
        if env.get("ALLOW_MODE_OVERRIDE") == "1":
            problems.append("production does not allow ALLOW_MODE_OVERRIDE=1")
        if self.call_cap is None and self.budget_usd is None:
            problems.append(
                "production needs LLM_DAILY_CALL_CAP or LLM_DAILY_BUDGET_USD"
            )
        if self.sandbox and not env.get("AGENT_MODEL"):
            problems.append("SANDBOX_MODE needs AGENT_MODEL for the demo")
        return problems
