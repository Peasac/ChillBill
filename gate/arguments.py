"""What each tool accepts, checked before anything is verified or forwarded.

The table follows ``docs/interfaces.md``. An ID goes into the path of an ERP request, so
one such as ``.`` or ``a/b`` could reach another route. No real record has such an ID.
"""

from __future__ import annotations

from typing import NamedTuple

from shared.contracts import ToolCall

MAX_VALUE_LENGTH = 200
"""Longest ID or search filter that is sent to the ERP."""

_MAX_ECHO = 1000
"""An unknown ID up to this long is repeated in full, so callers can recognise it."""

RECORD_NAMES = {
    "invoice_id": "invoice",
    "po_id": "purchase order",
    "vendor_id": "vendor",
    "entry_id": "journal entry",
}
"""What the ERP calls the record behind each ID in its own "not found" message."""


class _Accepted(NamedTuple):
    required: frozenset[str]
    optional: frozenset[str] = frozenset()


_WRITES = {
    "block_invoice": _Accepted(frozenset({"invoice_id", "reason"})),
    "post_invoice": _Accepted(
        frozenset({"invoice_id"}), frozenset({"gl_account", "tax_code"})
    ),
    "create_journal_entry": _Accepted(frozenset({"reference", "description", "lines"})),
    "reverse_journal_entry": _Accepted(frozenset({"entry_id", "reason"})),
    "release_payment": _Accepted(frozenset({"invoice_id", "amount", "iban"})),
    "update_vendor_bank": _Accepted(frozenset({"vendor_id", "iban", "reason"})),
}


def is_valid_id(value: str) -> bool:
    """Whether ``value`` can name a record and is safe as one path segment."""
    return (
        bool(value.strip())
        and len(value) <= MAX_VALUE_LENGTH
        and value != "."
        and ".." not in value
        and "/" not in value
        and "\\" not in value
    )


def shorten(value: str, limit: int) -> str:
    """Return ``value``, or its start and its length if it is over ``limit``."""
    if len(value) <= limit:
        return value
    return f"{value[:limit]}... ({len(value)} characters)"


def not_found(name: str, value: str) -> str:
    """Say that a record does not exist, worded as the ERP's own forwarded reply.

    Agents tell an unknown record from an outage by this wording.
    """
    record = RECORD_NAMES.get(name, name.removesuffix("_id").replace("_", " "))
    return f"ERP returned 404: {record} {shorten(value, _MAX_ECHO)} not found"


def argument_problems(call: ToolCall) -> list[str]:
    """List what is wrong with the arguments of a write. Unknown tools are skipped."""
    accepted = _WRITES.get(call.tool)
    if accepted is None:
        return []
    # None for a required argument is the same as leaving it out.
    given = {
        name
        for name, value in call.args.items()
        if value is not None or name not in accepted.required
    }
    problems = [
        f"{call.tool} does not accept the argument {shorten(name, 60)!r}."
        for name in sorted(given - accepted.required - accepted.optional)
    ]
    problems += [
        f"{call.tool} needs the argument {name!r}."
        for name in sorted(accepted.required - given)
    ]
    for name in sorted(RECORD_NAMES.keys() & given):
        value = str(call.args[name])
        if not is_valid_id(value):
            problems.append(f"{name} {shorten(value, 60)!r} is not a valid ID.")
    return problems
