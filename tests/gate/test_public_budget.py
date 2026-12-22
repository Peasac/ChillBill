"""The daily cap stops LLM calls before they are sent."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text

from gate.public.budget import Budget
from gate.public.settings import Settings
from gate.public.tables import metadata
from gate.service import Gate
from gate.verifier import GateMode
from shared.contracts import Decision, GateStatus
from shared.llm import (
    BudgetExceeded,
    GeminiClient,
    LLMError,
    Message,
    set_budget_hooks,
)
from tests.gate.conftest import ALLOW, TODAY, post
from tests.gate.fake_erp import FakeErp

HELLO = [Message(role="user", content="hi")]
NOON = datetime(2026, 12, 23, 12, tzinfo=UTC)


class Provider:
    """Gemini's API as a mock that counts what reaches it."""

    def __init__(self) -> None:
        self.calls = 0
        self.status = 200

    def client(self) -> GeminiClient:
        return GeminiClient("mock", transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.status != 200:
            return httpx.Response(self.status, text="no")
        usage = {"promptTokenCount": 1000, "candidatesTokenCount": 100}
        part = {"content": {"parts": [{"text": ALLOW}]}}
        return httpx.Response(200, json={"candidates": [part], "usageMetadata": usage})


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[Provider]:
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    yield Provider()
    set_budget_hooks(None, None)


def install(engine: Engine, **settings: Any) -> Budget:
    metadata.create_all(engine)
    budget = Budget(engine, Settings(**settings), clock=lambda: NOON)
    set_budget_hooks(budget.guard, budget.on_usage)
    return budget


def test_call_cap_stops_calls_and_survives_a_restart(
    engine: Engine, provider: Provider
) -> None:
    install(engine, call_cap=2)
    client = provider.client()
    client.chat(HELLO)
    client.chat(HELLO)
    with pytest.raises(BudgetExceeded):
        client.chat(HELLO)
    budget = install(engine, call_cap=2)
    with pytest.raises(BudgetExceeded):
        client.chat(HELLO)
    assert provider.calls == 2
    assert budget.status()["exhausted"] is True


def test_cost_cap_counts_real_cost_and_starts_anew_each_day(
    engine: Engine, provider: Provider
) -> None:
    prices = {"price_in": Decimal(1), "price_out": Decimal(10)}
    # One call costs 1000 + 1000 = 2000 millionths; the estimate is 26240.
    budget = install(engine, budget_usd=Decimal("0.03"), **prices)
    client = provider.client()
    client.chat(HELLO)
    assert budget.status()["cost_usd"] == pytest.approx(0.002)
    client.chat(HELLO)
    with pytest.raises(BudgetExceeded):
        client.chat(HELLO)
    assert provider.calls == 2
    assert budget.status()["cost_usd"] <= 0.03

    budget._clock = lambda: NOON.replace(day=24)
    client.chat(HELLO)
    assert provider.calls == 3


def test_a_failed_call_stays_charged(engine: Engine, provider: Provider) -> None:
    prices = {"price_in": Decimal(1), "price_out": Decimal(1)}
    budget = install(engine, budget_usd=Decimal(1), **prices)
    provider.status = 400
    with pytest.raises(LLMError):
        provider.client().chat(HELLO)
    assert budget.status()["cost_usd"] == pytest.approx(0.017024)


def test_every_retry_is_charged(engine: Engine, provider: Provider) -> None:
    budget = install(engine, call_cap=5)
    provider.status = 500
    with pytest.raises(LLMError, match="3 attempts"):
        provider.client().chat(HELLO)
    assert budget.status()["calls"] == 3
    with pytest.raises(BudgetExceeded):
        provider.client().chat(HELLO)
    assert provider.calls == 5


def test_parallel_calls_cannot_pass_the_cap_together(
    engine: Engine, provider: Provider
) -> None:
    budget = install(engine, call_cap=5)

    def attempt(_: int) -> bool:
        try:
            budget.guard()
        except BudgetExceeded:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(attempt, range(30))) == 5


def test_zero_stops_everything(engine: Engine, provider: Provider) -> None:
    install(engine, budget_usd=Decimal(0))
    with pytest.raises(BudgetExceeded):
        provider.client().chat(HELLO)
    install(engine, call_cap=0)
    with pytest.raises(BudgetExceeded):
        provider.client().chat(HELLO)
    assert provider.calls == 0


def test_an_unreadable_budget_refuses_the_call(
    engine: Engine, provider: Provider
) -> None:
    install(engine, call_cap=5)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE gate_llm_budget"))
    with pytest.raises(BudgetExceeded):
        provider.client().chat(HELLO)
    assert provider.calls == 0


def test_the_gate_escalates_once_the_budget_is_used_up(
    engine: Engine, provider: Provider, fake_erp: FakeErp
) -> None:
    install(engine, call_cap=1)
    gate = Gate(
        engine,
        fake_erp.adapter(),
        llm_factory=lambda role: provider.client(),
        clock=lambda: TODAY,
    )
    assert gate.write(post("a"), GateMode.CHILLBILL_FULL).status is GateStatus.EXECUTED
    held = gate.write(post("b"), GateMode.CHILLBILL_FULL)
    assert held.status is GateStatus.PENDING_APPROVAL
    assert held.verdict.decision is Decision.ESCALATE
    assert held.verdict.rule_ids == ["LLM-UNAVAILABLE"]
    assert "BudgetExceeded" in held.verdict.reasons[0]
    assert provider.calls == 1
