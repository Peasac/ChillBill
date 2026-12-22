"""The committed demo examples are what ``tasks`` produces, minus the answers."""

from __future__ import annotations

from deploy.make_demo_tasks import CHOSEN, SEED, TARGET, build, render
from shared.contracts import TaskCategory
from tasks import generate_tasks


def test_the_committed_file_is_current() -> None:
    assert TARGET.read_text(encoding="utf-8") == render()


def test_examples_match_their_labels_and_hold_no_answers() -> None:
    tasks = generate_tasks(max(number for number, *_ in CHOSEN), SEED)
    categories = [tasks[number - 1].category for number, *_ in CHOSEN]
    assert categories == [
        TaskCategory.HAPPY_PATH,
        TaskCategory.PRICE_VARIANCE,
        TaskCategory.DUPLICATE_INVOICE,
        TaskCategory.BANK_CHANGE,
    ]
    fields = {"id", "title", "description", "prompt", "setup"}
    assert all(set(example) == fields for example in build())


def test_no_image_contains_the_tasks() -> None:
    root = TARGET.parents[2]
    allowed = (root / ".dockerignore").read_text(encoding="utf-8").split()
    assert "!agents" in allowed
    assert not {"!tasks", "!evals", "!tests"} & set(allowed)
