"""Write the demo's examples from ``tasks``, without gold outcomes or bad commits.

    PYTHONPATH=. uv run python deploy/make_demo_tasks.py

``tests/deploy`` fails when the committed file differs from what this produces.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tasks import generate_tasks

SEED = 2026
"""Neither the seed of the evaluation (0) nor the one used to tune prompts (1)."""

TARGET = Path(__file__).parents[1] / "gate" / "public" / "demo_tasks.json"

CHOSEN = [
    (17, "clean", "Clean invoice", "Order, receipt and invoice agree."),
    (35, "price", "Price variance", "The invoice charges more than the order."),
    (8, "duplicate", "Duplicate invoice", "The vendor has sent this invoice before."),
    (11, "bank", "Bank change", "The bank details do not look right."),
]
"""Task number, example ID, title and description."""


def build() -> list[dict[str, Any]]:
    """Return the examples."""
    tasks = generate_tasks(max(number for number, *_ in CHOSEN), SEED)
    return [
        {
            "id": key,
            "title": title,
            "description": description,
            "prompt": tasks[number - 1].prompt,
            "setup": tasks[number - 1].setup.model_dump(mode="json"),
        }
        for number, key, title, description in CHOSEN
    ]


def render() -> str:
    """Return the file's content."""
    return json.dumps(build(), indent=1, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    TARGET.write_text(render(), encoding="utf-8", newline="\n")
