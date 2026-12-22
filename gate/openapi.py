"""Read operations out of an OpenAPI document, keyed by tool name."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_METHODS = ("get", "head", "options", "post", "put", "patch", "delete")


@dataclass(frozen=True)
class Operation:
    """One HTTP operation. ``name`` is the tool name it implements."""

    name: str
    method: str
    path: str
    path_params: frozenset[str] = field(default_factory=frozenset)
    query_params: frozenset[str] = field(default_factory=frozenset)
    has_body: bool = False

    @property
    def resource(self) -> str:
        """First fixed path segment, e.g. ``invoices``."""
        parts = [p for p in self.path.split("/") if p and not p.startswith("{")]
        return parts[0] if parts else ""


def parse_operations(document: dict[str, Any]) -> dict[str, Operation]:
    """Return every operation in ``document`` by tool name.

    Raises:
        ValueError: if two operations map to one name, since routing would be a guess.
    """
    found: dict[str, Operation] = {}
    for path, item in (document.get("paths") or {}).items():
        shared = item.get("parameters") or []
        for method in _METHODS:
            spec = item.get(method)
            if spec is None:
                continue
            params = [*shared, *(spec.get("parameters") or [])]
            operation = Operation(
                name=_tool_name(spec.get("operationId"), method, path),
                method=method.upper(),
                path=path,
                path_params=frozenset(re.findall(r"{(\w+)}", path)),
                query_params=frozenset(
                    p["name"] for p in params if p.get("in") == "query"
                ),
                has_body="requestBody" in spec,
            )
            if operation.name in found:
                raise ValueError(f"duplicate operation name {operation.name!r}")
            found[operation.name] = operation
    return found


def _tool_name(operation_id: str | None, method: str, path: str) -> str:
    """Strip the suffix FastAPI adds: ``get_po`` + path + method."""
    if not operation_id:
        return re.sub(r"\W+", "_", f"{method}{path}").strip("_")
    suffix = re.sub(r"\W", "_", path) + "_" + method
    return operation_id.removesuffix(suffix) or operation_id
