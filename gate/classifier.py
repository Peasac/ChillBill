"""Infer how recoverable each tool is from the ERP's OpenAPI document.

Three signals are combined, strongest first:

1. HTTP method: GET is a read. Nothing else is ever inferred to be a read.
2. Verb lexicon: ``release``, ``pay`` and ``delete`` cannot be taken back.
3. Reversal endpoints: a write is recoverable only if the API offers a way back, such
   as ``unblock`` for ``block`` or ``reverse`` for ``create``.

A write with no known way back is IRREVERSIBLE, and so is any unknown tool.

``python -m gate.classifier openapi.json`` prints the report for a document.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from gate.openapi import Operation, parse_operations
from shared.contracts import EffectClass

OVERRIDES_PATH = Path(__file__).with_name("overrides.yaml")

_IRREVERSIBLE_VERBS = frozenset(
    [
        "release",
        "pay",
        "disburse",
        "transfer",
        "wire",
        "remit",
        "send",
        "submit",
        "file",
        "delete",
        "remove",
        "purge",
        "destroy",
    ]
)
_STATE_VERBS = frozenset(["update", "set", "change", "edit", "rename", "replace"])
_LEDGER_VERBS = frozenset(["post", "book", "record"])
_UNDO_VERBS = frozenset(["reverse", "cancel", "void", "undo", "revert"])
_INVERSES = {
    "block": "unblock",
    "lock": "unlock",
    "hold": "unhold",
    "archive": "unarchive",
    "suspend": "resume",
    "disable": "enable",
    "close": "reopen",
}
_INVERSES |= {undo: do for do, undo in _INVERSES.items()}


@dataclass(frozen=True)
class Classification:
    """The effect class of one tool, and where it came from."""

    tool: str
    effect_class: EffectClass
    source: Literal["inferred", "override", "unknown"]
    reason: str


class EffectClassifier:
    """Effect classes for every operation in one OpenAPI document."""

    def __init__(
        self, document: dict[str, Any], overrides: dict[str, EffectClass] | None = None
    ) -> None:
        operations = parse_operations(document)
        self._known = {op.name: _infer(op, operations) for op in operations.values()}
        for tool, effect in (overrides or {}).items():
            operation = operations.get(tool)
            if operation is None:
                raise ValueError(f"override for unknown tool {tool!r}")
            if effect is EffectClass.READ and operation.method != "GET":
                # Reads skip verification, so this would be a hole in the gate.
                raise ValueError(f"{tool!r} is a {operation.method}, not a READ")
            self._known[tool] = Classification(
                tool, effect, "override", "set in overrides.yaml"
            )

    def classify(self, tool: str) -> Classification:
        """Return the class of ``tool``; unknown tools are IRREVERSIBLE."""
        return self._known.get(tool) or unknown_tool(tool)

    def report(self) -> list[Classification]:
        """Return every classification, sorted by tool name."""
        return [self._known[name] for name in sorted(self._known)]


def unknown_tool(tool: str) -> Classification:
    """Classify a tool the document does not describe."""
    return Classification(
        tool,
        EffectClass.IRREVERSIBLE,
        "unknown",
        "not described by the ERP's OpenAPI document",
    )


def load_overrides(path: Path = OVERRIDES_PATH) -> dict[str, EffectClass]:
    """Read ``overrides.yaml``: a mapping of tool name to effect class."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {
        str(tool): EffectClass(effect)
        for tool, effect in (data.get("overrides") or {}).items()
    }


def _infer(op: Operation, operations: dict[str, Operation]) -> Classification:
    effect, reason = _infer_effect(op, operations)
    return Classification(op.name, effect, "inferred", reason)


def _infer_effect(
    op: Operation, operations: dict[str, Operation]
) -> tuple[EffectClass, str]:
    verb = _verb(op)
    others = [other for other in operations.values() if other is not op]
    siblings = [other for other in others if other.resource == op.resource]

    if op.method in ("GET", "HEAD", "OPTIONS"):
        return EffectClass.READ, f"HTTP {op.method}"
    if op.method == "DELETE" or verb in _IRREVERSIBLE_VERBS:
        return EffectClass.IRREVERSIBLE, f"{op.method} with final verb {verb!r}"

    inverse = _INVERSES.get(verb)
    for other in siblings:
        if inverse is not None and _verb(other) == inverse:
            return EffectClass.REVERSIBLE, f"undone exactly by {other.name}"

    if verb in _STATE_VERBS or op.method in ("PUT", "PATCH"):
        for other in siblings:
            if other.method == "GET":
                return (
                    EffectClass.REVERSIBLE,
                    f"overwrites state that {other.name} can read and it can restore",
                )

    if verb in _UNDO_VERBS:
        for other in siblings:
            if other.method == "POST" and _verb(other) not in _UNDO_VERBS:
                return (
                    EffectClass.COMPENSATABLE,
                    f"an undo that {other.name} can compensate with a new record",
                )
    # A ledger posting is undone by a reversing document, on whichever resource.
    candidates = others if verb in _LEDGER_VERBS else siblings
    for other in candidates:
        if _verb(other) in _UNDO_VERBS and other.method == "POST":
            return EffectClass.COMPENSATABLE, f"compensated by {other.name}"

    return EffectClass.IRREVERSIBLE, "the API offers no way to undo it"


def _verb(op: Operation) -> str:
    return op.name.lower().split("_", 1)[0]


def main(argv: list[str]) -> int:
    """Print the classification report for an OpenAPI file."""
    if len(argv) != 1:
        print("usage: python -m gate.classifier <openapi.json>")
        return 2
    document = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    for row in EffectClassifier(document, load_overrides()).report():
        print(f"{row.tool:28} {row.effect_class:14} {row.source:9} {row.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
