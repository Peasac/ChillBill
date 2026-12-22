"""Baseline: one model with every tool, in a plain tool-calling loop."""

from __future__ import annotations

from agents.calling import tool_loop
from agents.prompts import NAIVE
from agents.runtime import Run

MAX_TURNS = 20


async def run_naive(run: Run, prompt: str) -> str:
    """Handle ``prompt`` and return the model's report."""
    return await tool_loop(
        run,
        system=NAIVE,
        user=prompt,
        max_turns=MAX_TURNS,
        may_finish=lambda: bool(run.tools.writes),
    )
