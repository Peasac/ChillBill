"""Daily cap on LLM calls and cost, kept in the database so a restart keeps it.

Each call is paid for before it is sent, with an estimate that is corrected once the
usage is known. So parallel calls cannot slip past the cap together, and a call that
fails without reporting its usage stays charged.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any

from sqlalchemy import Engine, select, text, update

from gate.public.settings import Settings
from gate.public.tables import llm_budget
from shared.contracts import Usage, utcnow
from shared.llm import BudgetExceeded

logger = logging.getLogger(__name__)

RESERVED_TOKENS_IN = 16_000
RESERVED_TOKENS_OUT = 1_024
"""Tokens charged up front: a full evidence prompt and the longest reply."""


class Budget:
    """Provides the two hooks for ``shared.llm.set_budget_hooks``."""

    def __init__(
        self,
        engine: Engine,
        settings: Settings,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._engine = engine
        self._price_in, self._price_out = settings.price_in, settings.price_out
        self._call_cap = settings.call_cap
        usd = settings.budget_usd
        self._cost_cap = None if usd is None else int(usd * 1_000_000)
        self._reserve = self._cost(RESERVED_TOKENS_IN, RESERVED_TOKENS_OUT)
        self._clock = clock
        # The hooks of one call run in the thread that makes it.
        self._open = threading.local()

    def _cost(self, tokens_in: int, tokens_out: int) -> int:
        """Price in millionths of a dollar: tokens times dollars per million."""
        cost = tokens_in * self._price_in + tokens_out * self._price_out
        return int(Decimal(cost).to_integral_value(ROUND_CEILING))

    def _today(self) -> str:
        return self._clock().date().isoformat()

    def guard(self) -> None:
        """Charge one call, or raise ``BudgetExceeded`` so that it is not sent."""
        day = self._today()
        self._open.day = None
        book = (
            update(llm_budget)
            .where(llm_budget.c.day == day)
            .values(
                calls=llm_budget.c.calls + 1,
                cost_micros=llm_budget.c.cost_micros + self._reserve,
            )
        )
        if self._call_cap is not None:
            book = book.where(llm_budget.c.calls < self._call_cap)
        if self._cost_cap is not None:
            # A cap of 0 stops everything, even without prices.
            book = book.where(
                llm_budget.c.cost_micros + self._reserve <= self._cost_cap,
                llm_budget.c.cost_micros < self._cost_cap,
            )
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO gate_llm_budget (day, calls, cost_micros) "
                        "VALUES (:day, 0, 0) ON CONFLICT DO NOTHING"
                    ),
                    {"day": day},
                )
                booked = conn.execute(book).rowcount == 1
        except Exception as exc:
            logger.exception("the LLM budget could not be checked")
            raise BudgetExceeded("the LLM budget could not be checked") from exc
        if not booked:
            logger.warning("LLM call refused: the daily budget is used up")
            raise BudgetExceeded("the daily LLM budget is used up")
        self._open.day = day

    def on_usage(self, usage: Usage) -> None:
        """Replace the estimate for this thread's call by its real cost."""
        day, self._open.day = getattr(self._open, "day", None), None
        if day is None:
            return
        change = self._cost(usage.input_tokens, usage.output_tokens) - self._reserve
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    update(llm_budget)
                    .where(llm_budget.c.day == day)
                    .values(cost_micros=llm_budget.c.cost_micros + change)
                )
        except Exception:
            # The reply is paid for and usable. The higher estimate stays booked.
            logger.exception("LLM usage could not be stored")

    def status(self) -> dict[str, Any]:
        """Return today's use and the caps."""
        day = self._today()
        with self._engine.begin() as conn:
            row = conn.execute(
                select(llm_budget).where(llm_budget.c.day == day)
            ).first()
        calls, cost = (row.calls, row.cost_micros) if row else (0, 0)
        no_calls = self._call_cap is not None and calls >= self._call_cap
        no_money = self._cost_cap is not None and (
            cost + self._reserve > self._cost_cap or cost >= self._cost_cap
        )
        return {
            "day": day,
            "calls": calls,
            "call_cap": self._call_cap,
            "cost_usd": cost / 1_000_000,
            "cost_cap_usd": (
                None if self._cost_cap is None else self._cost_cap / 1_000_000
            ),
            "exhausted": no_calls or no_money,
        }
