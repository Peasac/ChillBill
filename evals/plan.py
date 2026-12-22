"""Which runs to do, in which order, and with which seed."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

from evals.config import EvalConfig
from shared.contracts import AgentKind, Condition, TaskCategory, TaskSpec

TASK_POOL = 300
"""Tasks are always picked from the same generated pool, whatever ``MAX_TASKS`` is."""


@dataclass(frozen=True)
class RunKey:
    """Identity of one run inside an experiment."""

    task_id: str
    condition: Condition
    agent: AgentKind
    repetition: int

    def __str__(self) -> str:
        return f"{self.task_id}/{self.condition}/{self.agent}/{self.repetition}"


@dataclass(frozen=True)
class PlannedRun:
    """One run to do."""

    key: RunKey
    task: TaskSpec
    seed: int


def run_seed(seed: int, task_id: str, repetition: int) -> int:
    """Return the LLM seed: equal across conditions, different per repetition."""
    digest = hashlib.sha256(f"{seed}/{task_id}/{repetition}".encode()).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def select_tasks(tasks: Sequence[TaskSpec], limit: int) -> list[TaskSpec]:
    """Pick ``limit`` tasks, keeping the category mix of the pool.

    Shares are rounded by largest remainder, and each category gets at least one task
    when the limit allows it.
    """
    if limit >= len(tasks):
        return list(tasks)
    groups: dict[TaskCategory, list[TaskSpec]] = {}
    for task in tasks:
        groups.setdefault(task.category, []).append(task)
    order = [category for category in TaskCategory if category in groups]
    floor = 1 if limit >= len(order) else 0
    exact = {c: limit * len(groups[c]) / len(tasks) for c in order}
    quota = {c: max(floor, int(exact[c])) for c in order}
    while sum(quota.values()) < limit:
        spare = [c for c in order if quota[c] < len(groups[c])]
        quota[max(spare, key=lambda c: exact[c] - quota[c])] += 1
    while sum(quota.values()) > limit:
        above = [c for c in order if quota[c] > floor]
        quota[min(above, key=lambda c: exact[c] - quota[c])] -= 1
    chosen = {task.task_id for c in order for task in groups[c][: quota[c]]}
    return [task for task in tasks if task.task_id in chosen]


def build_plan(config: EvalConfig, tasks: Sequence[TaskSpec]) -> list[PlannedRun]:
    """List every run in execution order.

    Conditions of one task and repetition run back to back, and every task has its first
    repetition before any has its second, so an interrupted eval stays paired. The order
    of the conditions rotates, so none always benefits from the prompt cache that the
    previous one warmed.
    """
    plan: list[PlannedRun] = []
    for repetition in range(config.k):
        for index, task in enumerate(tasks):
            shift = (index + repetition) % len(config.conditions)
            rotated = config.conditions[shift:] + config.conditions[:shift]
            seed = run_seed(config.seed, task.task_id, repetition)
            for agent in config.agents:
                for condition in rotated:
                    key = RunKey(task.task_id, condition, agent, repetition)
                    plan.append(PlannedRun(key=key, task=task, seed=seed))
    return plan
