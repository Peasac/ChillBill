"""Infer how recoverable each tool is from the ERP's OpenAPI document.

Four signals are combined, strongest first:

1. HTTP method: only a GET can be a read, unless its verb is final as in
   ``GET /labels/{id}/print``. DELETE is final.
2. Final verbs and nouns, in the operation ID or the path: ``release``, ``pay`` and
   ``terminate`` cannot be taken back, and neither can a new ``refund`` or ``message``.
3. Known verbs: only a verb known to be recoverable can be classified as such.
4. A way back on the same resource: ``unblock`` for ``block``, ``reverse`` for
   ``create``, or a GET that shows the state an update overwrites.

Everything else is IRREVERSIBLE: an unknown verb, an ID and a path that disagree, a
write without a way back, and any unknown tool. Guessing wrong then costs an approval,
not money.

``python -m gate.classifier openapi.json`` prints the report for a document.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from gate.openapi import Operation, parse_operations
from shared.contracts import EffectClass

OVERRIDES_PATH = Path(__file__).with_name("overrides.yaml")


def _lexicon(text: str) -> frozenset[str]:
    return frozenset(text.split())


_FINAL_WORDS = _lexicon(
    """
    release released pay paid repay prepay payout disburse disbursed remit remitted
    send sent resend submit submitted delete deleted purge purged destroy destroyed
    erase wipe terminate terminated refund refunded reimburse reimbursed
    dispatch dispatched execute executed approve approved
    """
)
"""Final wherever they appear in an operation ID or at the end of a path."""

_FINAL_VERBS = _FINAL_WORDS | _lexicon(
    """
    accept authorise authorize broadcast buy capture charge clear commit confirm deliver
    dismiss drop email expire file finalise finalize fire issue launch mail merge notify
    order print process publish remove reset revoke run sell settle ship sign start
    transfer trigger wire withdraw
    """
)
"""Final only as the verb: ``email`` is one in ``email_customer``, but a noun in
``update_vendor_email``."""

_FINAL_NOUNS = _lexicon(
    """
    disbursement email message notification payment payout payroll refund reimbursement
    remittance sms transfer withdrawal
    """
)
"""Creating one of these moves money or tells somebody something."""

_READ_VERBS = _lexicon(
    """
    check count download export fetch find get list lookup query read search show view
    """
)
_STATE_VERBS = frozenset(
    ["update", "set", "change", "edit", "modify", "patch", "rename", "replace"]
)
_CREATE_VERBS = frozenset(["create", "add", "insert", "register"])
_LEDGER_VERBS = frozenset(["post", "book", "record"])
_UNDO_VERBS = frozenset(["reverse", "cancel", "void", "undo", "revert"])
_INVERSES = {
    "block": "unblock",
    "lock": "unlock",
    "hold": "unhold",
    "archive": "unarchive",
    "suspend": "resume",
    "disable": "enable",
    "deactivate": "activate",
    "close": "reopen",
}
_INVERSES |= {undo: do for do, undo in _INVERSES.items()}
_KNOWN_VERBS = frozenset().union(
    _FINAL_VERBS,
    _READ_VERBS,
    _STATE_VERBS,
    _CREATE_VERBS,
    _LEDGER_VERBS,
    _UNDO_VERBS,
    _INVERSES,
)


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
    others = [_Action.of(other) for other in operations.values() if other is not op]
    effect, reason = _infer_effect(_Action.of(op), others)
    return Classification(op.name, effect, "inferred", reason)


@dataclass(frozen=True)
class _Action:
    """What an operation does, read from its ID and its path.

    ``verb`` is None if it is unknown, or if ID and path name different verbs.
    ``target`` is the path without a verb at its end: ``("invoices", "{}")`` for
    ``/invoices/{id}/post``. ``words`` are those of the ID, or of the path without one.
    """

    op: Operation
    verb: str | None
    words: tuple[str, ...]
    path_words: tuple[str, ...]
    target: tuple[str, ...]

    @classmethod
    def of(cls, op: Operation) -> _Action:
        path = op.segments
        last = _words(path[-1]) if path and path[-1] != "{}" else ()
        # The first segment is a resource unless a verb stands alone, as in /blockUser.
        path_verb = last[0] if last and last[0] in _KNOWN_VERBS else None
        target = path if path_verb is None else path[:-1]
        fixed = tuple(word for part in path if part != "{}" for word in _words(part))
        if not op.named:
            return cls(op, path_verb, fixed, last, target)
        words = _words(op.name)
        verb = words[0] if words and words[0] in _KNOWN_VERBS else None
        if verb is None and words and _singular(words[0]) in map(_singular, fixed):
            # Noun first, as in ``shipments_cancel``.
            verb = words[-1] if words[-1] in _KNOWN_VERBS else None
        if path_verb is not None and path_verb != verb:
            verb = None
        return cls(op, verb, words, last, target)

    @property
    def verbs(self) -> set[str]:
        """Every word in the place of a verb, whether or not they agree."""
        found = set(self.path_words[:1])
        if self.op.named:
            found |= {*self.words[:1], self.verb or ""}
        return found

    @property
    def final_word(self) -> str | None:
        """A word that makes this write final, if there is one."""
        words = {*self.words, *self.path_words}
        fixed = [part for part in self.op.segments if part != "{}"]
        # In payment_terms or /payments/{id}/notes the noun is not what is written.
        nouns = {*self.words[-1:], *(_words(fixed[-1])[-1:] if fixed else ())}
        if self.op.method == "POST":
            nouns |= words
        hits = (words & _FINAL_WORDS) | (self.verbs & _FINAL_VERBS)
        hits |= {word for word in nouns if _singular(word) in _FINAL_NOUNS}
        return min(hits, default=None)


def _infer_effect(action: _Action, others: list[_Action]) -> tuple[EffectClass, str]:
    op, verb = action.op, action.verb
    if op.method in ("GET", "HEAD", "OPTIONS"):
        final = min(action.verbs & _FINAL_VERBS, default=None)
        if final and not (op.named and action.words[0] in _READ_VERBS):
            return EffectClass.IRREVERSIBLE, f"{op.method}, but the verb is {final!r}"
        return EffectClass.READ, f"HTTP {op.method}"
    if op.method == "DELETE":
        return EffectClass.IRREVERSIBLE, "HTTP DELETE"
    if (word := action.final_word) is not None:
        return EffectClass.IRREVERSIBLE, f"{op.method} with the final word {word!r}"

    if verb in _INVERSES:
        for other in others:
            if other.verb == _INVERSES[verb] and _same_object(action, other):
                return EffectClass.REVERSIBLE, f"undone exactly by {other.op.name}"

    if verb in _STATE_VERBS or (not op.named and op.method in ("PUT", "PATCH")):
        for other in others:
            if other.op.method == "GET" and _shows(other, action):
                return (
                    EffectClass.REVERSIBLE,
                    f"overwrites state that {other.op.name} can read and it can "
                    "restore",
                )

    if verb in _UNDO_VERBS:
        for other in others:
            if _creates(other) and (*other.target, "{}") == action.target:
                return (
                    EffectClass.COMPENSATABLE,
                    f"an undo that {other.op.name} can compensate with a new record",
                )
    if _creates(action) or verb in _LEDGER_VERBS:
        for other in others:
            if (
                other.op.method == "POST"
                and other.verb in _UNDO_VERBS
                and other.final_word is None
                and _undoes(other, action)
            ):
                return EffectClass.COMPENSATABLE, f"compensated by {other.op.name}"

    return EffectClass.IRREVERSIBLE, "no known way to undo it"


def _creates(action: _Action) -> bool:
    """Whether this adds a record to a collection."""
    if action.op.method != "POST" or action.target[-1:] in ((), ("{}",)):
        return False
    if action.op.named:
        return action.verb in _CREATE_VERBS
    return action.verb is None


def _undoes(undo: _Action, action: _Action) -> bool:
    """Whether ``undo`` works on the record that ``action`` wrote.

    Either on the same resource, or on the one that ``action`` returns: posting an
    invoice returns a ``JournalEntry``, and ``/journal-entries/{id}/reverse`` undoes it.
    """
    if undo.target[-1:] != ("{}",):
        return False
    if undo.target in (action.target, (*action.target, "{}")):
        return True
    return action.op.returns is not None and _object(undo.target[-2]) == _object(
        action.op.returns
    )


def _shows(read: _Action, action: _Action) -> bool:
    """Whether a GET shows the state that an update overwrites.

    Without an operation ID, the end of the path may be an unknown verb, as in
    ``PUT /orders/{id}/ship``, so only a GET on exactly the same path counts.
    """
    if read.op.segments == action.op.segments:
        return True
    shown = read.op.segments
    return (
        action.op.named
        and shown[-1:] == ("{}",)
        and action.op.segments[: len(shown)] == shown
    )


def _same_object(a: _Action, b: _Action) -> bool:
    """Whether two verbs act on the same thing, by path and by operation ID."""
    if a.op.method != b.op.method or a.target != b.target:
        return False
    if a.path_words[1:] != b.path_words[1:]:
        return False
    if a.target[-1:] == ("{}",):
        return True
    # A path such as /rpc does not say what the verb applies to.
    return bool(a.words[1:]) and a.words[1:] == b.words[1:]


def _words(text: str) -> tuple[str, ...]:
    """Split snake_case, kebab-case and camelCase into lower-case words."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return tuple(re.findall(r"[^\W_]+", spaced.lower()))


def _singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


def _object(text: str) -> tuple[str, ...]:
    """Reduce ``journal-entries`` and ``JournalEntry`` to the same words."""
    return tuple(_singular(word) for word in _words(text))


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
