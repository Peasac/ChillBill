"""Exception task generator, gold outcomes and deterministic grader."""

from tasks.generator import generate_tasks
from tasks.grader import grade

__all__ = ["generate_tasks", "grade"]
