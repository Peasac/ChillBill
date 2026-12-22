"""HTTP clients for the ERP admin API and the gate's approval and audit API."""

from __future__ import annotations

from typing import Any

import httpx

from shared.contracts import (
    SESSION_HEADER,
    ApprovalAction,
    ApprovalRequest,
    ApprovalStatus,
    AuditRecord,
    ChainStatus,
    ErpSnapshot,
    ResetRequest,
)

APPROVER = "eval-oracle"
_PAGE = 100


class _Client:
    def __init__(self, url: str, transport: httpx.BaseTransport | None = None) -> None:
        self.url = url
        self.mcp_url = f"{url}/mcp"
        self._http = httpx.Client(base_url=url, timeout=120.0, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _call(
        self,
        method: str,
        path: str,
        session_id: str,
        *,
        json: Any = None,
        params: dict[str, str | int] | None = None,
    ) -> Any:
        reply = self._http.request(
            method, path, json=json, params=params, headers={SESSION_HEADER: session_id}
        )
        reply.raise_for_status()
        return reply.json() if reply.content else None


class ErpClient(_Client):
    """Admin API of ``erp_mock``."""

    def reset(self, session_id: str, request: ResetRequest) -> ErpSnapshot:
        """Rebuild the session and return its initial state."""
        body = request.model_dump(mode="json")
        return ErpSnapshot.model_validate(
            self._call("POST", "/admin/reset", session_id, json=body)
        )

    def snapshot(self, session_id: str) -> ErpSnapshot:
        """Return the full state of the session."""
        return ErpSnapshot.model_validate(
            self._call("GET", "/admin/snapshot", session_id)
        )

    def delete(self, session_id: str) -> None:
        """Drop the session."""
        self._call("DELETE", "/admin/session", session_id)


class GateClient(_Client):
    """Approval and audit API of ``gate``."""

    def pending(self, session_id: str) -> list[ApprovalRequest]:
        """Return the held writes, oldest first."""
        params: dict[str, str | int] = {"status": ApprovalStatus.PENDING.value}
        rows = self._call("GET", "/approvals", session_id, params=params)
        found = [ApprovalRequest.model_validate(row) for row in rows]
        return sorted(found, key=lambda a: (a.created_at, a.approval_id))

    def resolve(
        self, session_id: str, approval_id: str, *, approve: bool
    ) -> ApprovalRequest:
        """Approve or reject one held write. ``outcome`` tells whether it executed."""
        verb = "approve" if approve else "reject"
        body = ApprovalAction(resolved_by=APPROVER).model_dump(mode="json")
        path = f"/approvals/{approval_id}/{verb}"
        return ApprovalRequest.model_validate(
            self._call("POST", path, session_id, json=body)
        )

    def audit(self, session_id: str) -> list[AuditRecord]:
        """Return every audit record of the session in order."""
        records: list[AuditRecord] = []
        while True:
            after = records[-1].seq if records else 0
            params: dict[str, str | int] = {"after_seq": after, "limit": _PAGE}
            rows = self._call("GET", "/audit", session_id, params=params)
            page = [AuditRecord.model_validate(row) for row in rows]
            page = [record for record in page if record.seq > after]
            if not page:
                return records
            records += page

    def chain(self, session_id: str) -> ChainStatus:
        """Verify the session's audit chain."""
        return ChainStatus.model_validate(
            self._call("GET", "/audit/verify", session_id)
        )
