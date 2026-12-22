"""Check a running stack end to end. Calls no LLM.

    uv run python deploy/smoke.py [--gate URL] [--ui URL]

Works in its own session: one write that the gate executes, one that it holds, the
audit chain, and the held write in the UI's inbox. It then rejects the held write.
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from typing import Any

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

INVOICE = "INV-00001"


def check(name: str, ok: bool, detail: object = "") -> None:
    """Print one result and stop at the first failure."""
    print(f"{'ok  ' if ok else 'FAIL'} {name} {detail}".rstrip())
    if not ok:
        raise SystemExit(1)


async def writes(gate: str, session: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send both writes over MCP, as an agent would."""
    headers = {"X-Session-Id": session, "X-Agent-Id": "smoke"}
    async with Client(StreamableHttpTransport(f"{gate}/mcp", headers=headers)) as mcp:
        block = await mcp.call_tool(
            "block_invoice", {"invoice_id": INVOICE, "reason": "smoke test"}
        )
        entry = await mcp.call_tool(
            "create_journal_entry",
            {
                "reference": "SMOKE-1",
                "description": "smoke test",
                "lines": [
                    {"gl_account": "400000", "debit": "10.00"},
                    {"gl_account": "415000", "credit": "10.00"},
                ],
            },
        )
    return block.structured_content or {}, entry.structured_content or {}


def main() -> None:
    """Run the checks in order."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--gate", default="http://localhost:8000")
    parser.add_argument("--ui", default="http://localhost:3000")
    args = parser.parse_args()
    gate, ui = args.gate.rstrip("/"), args.ui.rstrip("/")
    session = f"smoke-{uuid.uuid4().hex[:12]}"
    print(f"session {session}")

    # Generous: a hosted database may need to wake up, and the session is seeded first.
    with httpx.Client(headers={"X-Session-Id": session}, timeout=60) as http:
        for name, url in (("gate", gate), ("ui", ui)):
            health = http.get(f"{url}/health")
            check(f"{name} health", health.json() == {"status": "ok"})

        block, entry = asyncio.run(writes(gate, session))
        check("write executed", block.get("status") == "EXECUTED", block.get("status"))
        status = entry.get("status")
        check("write held", status == "PENDING_APPROVAL", status)
        approval = entry["approval_id"]

        chain = http.get(f"{gate}/audit/verify").json()
        check("audit chain", chain["valid"] and chain["records"] >= 3, chain)
        check("inbox shows the held write", approval in http.get(ui).text, approval)

        rejected = http.post(
            f"{gate}/approvals/{approval}/reject", json={"resolved_by": "smoke test"}
        )
        check("held write rejected", rejected.json().get("status") == "REJECTED")
        chain = http.get(f"{gate}/audit/verify").json()
        check("audit chain after the decision", chain["valid"], chain)


if __name__ == "__main__":
    main()
