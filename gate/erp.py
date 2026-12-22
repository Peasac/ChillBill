"""Adapter to the ERP behind the gate.

``Erp`` is the seam for a real SAP adapter: it needs the API description, a consistent
view of the records, and a way to run one tool. ``HttpErp`` implements it for the REST
API described in ``docs/interfaces.md``, finding each tool's route in the OpenAPI
document.
"""

from __future__ import annotations

from typing import Any, Protocol
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from gate.arguments import MAX_VALUE_LENGTH, is_valid_id, not_found, shorten
from gate.openapi import Operation, parse_operations
from shared.contracts import SESSION_HEADER, ErpSnapshot


class ErpError(Exception):
    """The ERP refused or could not serve a request.

    ``outcome_unknown`` is True when a write may have been applied anyway, for example
    after a timeout.
    """

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


class Erp(Protocol):
    """What the gate needs from a system of record."""

    def openapi(self) -> dict[str, Any]:
        """Return the OpenAPI document."""
        ...

    def snapshot(self, session_id: str) -> ErpSnapshot:
        """Return a consistent view of the records.

        An adapter for a large system may return only the records related to open
        work, but it must include every invoice of the vendors involved.
        """
        ...

    def call(self, tool: str, args: dict[str, Any], session_id: str) -> dict[str, Any]:
        """Run one tool. Never retried, so a write is sent at most once.

        A malformed ID must not be sent. A read answers it with ``not_found``.
        """
        ...


class HttpErp:
    """REST adapter. The OpenAPI document is fetched once, on first use."""

    def __init__(self, base_url: str, client: httpx.Client | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._http = client or httpx.Client(timeout=30.0)
        self._document: dict[str, Any] | None = None
        self._operations: dict[str, Operation] = {}

    def openapi(self) -> dict[str, Any]:
        """Return the OpenAPI document. A failed fetch is not cached."""
        if self._document is None:
            document = self._request("GET", "/openapi.json")
            try:
                self._operations = parse_operations(document)
            except (ValueError, AttributeError, KeyError, TypeError) as exc:
                raise ErpError(f"ERP OpenAPI document is unusable: {exc}") from exc
            self._document = document
        return self._document

    def snapshot(self, session_id: str) -> ErpSnapshot:
        """Return the full state of one session."""
        data = self._request("GET", "/admin/snapshot", session_id=session_id)
        try:
            return ErpSnapshot.model_validate(data)
        except ValidationError as exc:
            raise ErpError(
                f"ERP snapshot is invalid ({exc.error_count()} errors)"
            ) from exc

    def call(self, tool: str, args: dict[str, Any], session_id: str) -> dict[str, Any]:
        """Send ``args`` to the route behind ``tool``."""
        self.openapi()
        operation = self._operations.get(tool)
        if operation is None:
            raise ErpError(f"the ERP has no operation for tool {tool!r}")
        rest = dict(args)
        path = operation.path
        for name in operation.path_params:
            value = str(rest.pop(name, ""))
            if not is_valid_id(value):
                if operation.method == "GET":
                    raise ErpError(not_found(name, value))
                raise ErpError(f"{name} {shorten(value, 60)!r} is not a valid ID")
            path = path.replace(f"{{{name}}}", quote(value, safe=""))
        query = {k: rest.pop(k) for k in list(rest) if k in operation.query_params}
        for name, value in query.items():
            if len(str(value)) > MAX_VALUE_LENGTH:
                raise ErpError(f"{name} is longer than {MAX_VALUE_LENGTH} characters")
        if rest and not operation.has_body:
            raise ErpError(f"{tool} does not accept {', '.join(sorted(rest))}")
        return self._request(
            operation.method,
            path,
            session_id=session_id,
            params=query,
            body=rest if operation.has_body else None,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        session_id: str | None = None,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {SESSION_HEADER: session_id} if session_id else {}
        is_write = method != "GET"
        try:
            reply = self._http.request(
                method, self._base + path, params=params, json=body, headers=headers
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ErpError(f"ERP is unreachable: {type(exc).__name__}") from exc
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise ErpError(
                f"ERP request failed: {type(exc).__name__}", outcome_unknown=is_write
            ) from exc
        if reply.status_code >= 400:
            raise ErpError(
                f"ERP returned {reply.status_code}: {_detail(reply)}",
                outcome_unknown=is_write and reply.status_code >= 500,
            )
        try:
            data = reply.json()
        except ValueError as exc:
            raise ErpError("ERP reply is not JSON", outcome_unknown=is_write) from exc
        if not isinstance(data, dict):
            raise ErpError("ERP reply is not an object", outcome_unknown=is_write)
        return data


def _detail(reply: httpx.Response) -> str:
    try:
        data = reply.json()
    except ValueError:
        return reply.text[:500]
    return str(data.get("detail", data) if isinstance(data, dict) else data)[:500]
