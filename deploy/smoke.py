"""Check a running stack end to end. Calls no LLM.

    uv run python deploy/smoke.py [--gate URL] [--ui URL]

Works in a session of its own: one write that the gate executes, one that it holds, the
audit chain, and the held write in the UI's inbox. It then rejects the held write.

On a public deployment it does the same as a visitor would, in a sandbox, and checks
that strangers are kept out. It needs no password or token, and with SANDBOX_MODE off it
only checks that strangers are kept out.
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


def check_strangers(http: httpx.Client, gate: str, ui: str) -> bool:
    """Check that nobody gets in uninvited. Return whether there is a sandbox."""
    for path in ("/approvals", "/audit", "/metrics", "/budget"):
        status = http.get(f"{gate}{path}").status_code
        check(f"gate refuses a stranger: {path}", status == 401, status)
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    status = http.post(f"{gate}/mcp", json=listing).status_code
    check("gate refuses a stranger: /mcp", status == 401, status)
    status = http.get(f"{ui}/api/approvals").status_code
    check("UI refuses a stranger", status == 401, status)
    return "Start a sandbox" in http.get(f"{ui}/welcome").text


def start_sandbox(http: httpx.Client, ui: str) -> str:
    """Start a sandbox like a visitor and return its session ID."""
    reply = http.post(f"{ui}/api/sandbox", data={"action": "start"})
    cookie = reply.cookies.get("chillbill_sandbox") or ""
    check("sandbox started", cookie != "", reply.headers.get("location"))
    # Sent by hand, because a client keeps a Secure cookie back over plain HTTP.
    http.headers["Cookie"] = f"chillbill_sandbox={cookie}"
    return cookie.split(".")[1]


def main() -> None:
    """Run the checks in order."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--gate", default="http://localhost:8000")
    parser.add_argument("--ui", default="http://localhost:3000")
    parser.add_argument(
        "--expect-sandbox",
        action="store_true",
        help="fail if the public deployment offers no sandbox",
    )
    args = parser.parse_args()
    gate, ui = args.gate.rstrip("/"), args.ui.rstrip("/")

    # Generous: a hosted database may need to wake up, and the session is seeded first.
    with httpx.Client(timeout=60) as http:
        for name, url in (("gate", gate), ("ui", ui)):
            health = http.get(f"{url}/health")
            check(f"{name} health", health.json() == {"status": "ok"})

        session = f"smoke-{uuid.uuid4().hex[:12]}"
        public = http.get(f"{gate}/audit/verify").status_code == 401
        if public:
            sandbox = check_strangers(http, gate, ui)
            check("sandbox offered", sandbox or not args.expect_sandbox)
            if not sandbox:
                print("The sandbox is off, so the rest cannot be checked from outside.")
                return
            session = start_sandbox(http, ui)
        else:
            print(f"session {session}")
        http.headers["X-Session-Id"] = session

        block, entry = asyncio.run(writes(gate, session))
        check("write executed", block.get("status") == "EXECUTED", block.get("status"))
        status = entry.get("status")
        check("write held", status == "PENDING_APPROVAL", status)
        approval = entry["approval_id"]

        chain = http.get(f"{ui}/api/audit/verify").json()
        check("audit chain", chain["valid"] and chain["records"] >= 3, chain)
        check("inbox shows the held write", approval in http.get(ui).text, approval)

        reject = f"approvals/{approval}/reject"
        body = {"resolved_by": "smoke test"}
        if public:
            status = http.post(f"{gate}/{reject}", json=body).status_code
            check("an agent cannot decide", status == 401, status)
        rejected = http.post(f"{ui}/api/{reject}", json=body)
        check("held write rejected", rejected.json().get("status") == "REJECTED")
        chain = http.get(f"{ui}/api/audit/verify").json()
        check("audit chain after the decision", chain["valid"], chain)
        if public:
            data = {"action": "leave"}
            left = http.post(f"{ui}/api/sandbox", data=data)
            check("sandbox ended", left.status_code == 303)


if __name__ == "__main__":
    main()
