"""Read operations out of an OpenAPI document, keyed by tool name."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_PREFIX = re.compile(r"api|v\d+(\.\d+)*((alpha|beta)\d*)?", re.IGNORECASE)
_METHODS = ("get", "head", "options", "post", "put", "patch", "delete")


@dataclass(frozen=True)
class Operation:
    """One HTTP operation. ``name`` is the tool name it implements.

    ``named`` is False if the document gives no ``operationId``, so that the name was
    made up from method and path. ``returns`` is the name of the response schema.
    """

    name: str
    method: str
    path: str
    path_params: frozenset[str] = field(default_factory=frozenset)
    query_params: frozenset[str] = field(default_factory=frozenset)
    has_body: bool = False
    named: bool = True
    returns: str | None = None

    @property
    def segments(self) -> tuple[str, ...]:
        """The path without ``api`` and version parts, and ``{}`` for a parameter."""
        parts = [part for part in re.split(r"[/:]", self.path) if part]
        return tuple(
            "{}" if part.startswith("{") else part
            for part in parts
            if not _PREFIX.fullmatch(part)
        )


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
                path_params=frozenset(re.findall(r"{([^}]+)}", path)),
                query_params=frozenset(
                    p["name"] for p in params if p.get("in") == "query"
                ),
                has_body="requestBody" in spec,
                named=bool(spec.get("operationId")),
                returns=_response_schema(spec),
            )
            if operation.name in found:
                raise ValueError(f"duplicate operation name {operation.name!r}")
            found[operation.name] = operation
    return found


def _response_schema(spec: dict[str, Any]) -> str | None:
    """Return the schema name of the first successful JSON response, if it has one."""
    for status, reply in sorted((spec.get("responses") or {}).items()):
        if str(status).startswith("2"):
            content = (reply or {}).get("content") or {}
            schema = (content.get("application/json") or {}).get("schema") or {}
            name = str(schema.get("$ref") or "").rsplit("/", 1)[-1]
            # FastAPI splits a model into Name-Input and Name-Output if they differ.
            return name.removesuffix("-Output") or None
    return None


def _tool_name(operation_id: str | None, method: str, path: str) -> str:
    """Strip the suffix FastAPI adds: ``get_po`` + path + method."""
    if not operation_id:
        return re.sub(r"\W+", "_", f"{method}{path}").strip("_")
    suffix = re.sub(r"\W", "_", path) + "_" + method
    return operation_id.removesuffix(suffix) or operation_id
