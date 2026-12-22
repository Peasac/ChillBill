"""Real services as separate processes, and scripts for the fake model."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

import httpx

from agents import run_agent
from shared.contracts import (
    SESSION_HEADER,
    AgentKind,
    AgentResult,
    ApprovalRequest,
    AuditRecord,
    ChainStatus,
    ErpSnapshot,
    Invoice,
    InvoiceStatus,
    ResetRequest,
)
from shared.llm import FakeLLM, LLMResponse, ToolRequest

ROOT = Path(__file__).resolve().parents[2]
UI_SERVER = ROOT / "ui" / ".next" / "standalone" / "server.js"
STARTUP_S = 90

# Shared, because creating a client is slow. It keeps no idle connections, which would
# be dead after a service restarts.
_HTTP = httpx.Client(timeout=60, limits=httpx.Limits(max_keepalive_connections=0))

Step = LLMResponse | str | Exception
Call = tuple[str, dict[str, Any]]

# Everything a service reads from its environment is set by the test, so settings and
# keys of the developer cannot change a result or reach a real model.
_INHERITED = (
    "PATH",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "LANG",
    "LD_LIBRARY_PATH",
    "VIRTUAL_ENV",
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


_POLL = httpx.Timeout(5, connect=0.3)


@dataclass
class Service:
    """One process that serves HTTP. It keeps its port and data over a restart."""

    name: str
    command: Sequence[str]
    env: dict[str, str]
    folder: Path
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen[bytes] | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def log(self) -> Path:
        return self.folder / f"{self.name}.log"

    def start(self) -> Self:
        """Launch the process without waiting for it."""
        env = {k: v for k, v in os.environ.items() if k.upper() in _INHERITED}
        env |= {"PORT": str(self.port), "HOST": "127.0.0.1", **self.env}
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                self.command,
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        return self

    def wait(self) -> Self:
        """Return once ``/health`` answers."""
        assert self.process is not None
        deadline = time.monotonic() + STARTUP_S
        while time.monotonic() < deadline and self.process.poll() is None:
            with suppress(httpx.HTTPError):
                if _HTTP.get(f"{self.url}/health", timeout=_POLL).status_code == 200:
                    return self
            time.sleep(0.05)
        log = self.log.read_text(encoding="utf-8", errors="replace")
        self.stop()
        raise RuntimeError(f"{self.name} did not start:\n{log[-3000:]}")

    def stop(self) -> None:
        """Kill the process, as a crash or a redeployment would."""
        if self.process is not None:
            self.process.kill()
            self.process.wait(timeout=30)
            self.process = None
            self._wait_until_closed()

    def _wait_until_closed(self) -> None:
        """On Windows, ``python`` of a venv is a launcher that ends before it."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            # Binding tells at once. A refused connection takes two seconds on Windows.
            with socket.socket() as probe, suppress(OSError):
                if os.name != "nt":
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", self.port))
                return
            time.sleep(0.05)
        raise RuntimeError(f"{self.name} still listens on port {self.port}")


@contextmanager
def running(*services: Service) -> Iterator[None]:
    """Start the services together, and stop every one even if stopping one fails."""
    with ExitStack() as cleanup:
        for service in services:
            cleanup.callback(service.stop)
            service.start()
        for service in services:
            service.wait()
        yield


def sqlite(folder: Path, name: str) -> str:
    return f"sqlite:///{(folder / f'{name}.db').as_posix()}"


def erp_service(folder: Path, module: str = "erp_mock") -> Service:
    """The mock ERP, or another ``module`` that serves it."""
    env = {"DATABASE_URL": sqlite(folder, "erp")}
    return Service("erp", [sys.executable, "-m", module], env, folder)


def gate_service(folder: Path, erp: Service) -> Service:
    """The gate with rules only. A call to a model would fail: nothing listens there."""
    env = {
        "DATABASE_URL": sqlite(folder, "gate"),
        "ERP_URL": erp.url,
        "GATE_MODE": "rules_only",
        "LLM_PROVIDER": "ollama",
        "OLLAMA_HOST": "http://127.0.0.1:9",
    }
    return Service("gate", [sys.executable, "-m", "gate"], env, folder)


@dataclass
class Stack:
    """The ERP and the gate as seen by one session."""

    erp: Service
    gate: Service
    session: str

    @property
    def headers(self) -> dict[str, str]:
        return {SESSION_HEADER: self.session}

    def other(self, session: str) -> Stack:
        """The same services in another session."""
        return Stack(self.erp, self.gate, session)

    def http(
        self, service: Service, method: str, path: str, **extra: Any
    ) -> httpx.Response:
        return _HTTP.request(method, service.url + path, headers=self.headers, **extra)

    def _get(self, service: Service, path: str) -> Any:
        reply = self.http(service, "GET", path)
        assert reply.status_code == 200, reply.text
        return reply.json()

    def reset(self, setup: ResetRequest | None = None) -> ErpSnapshot:
        body = (setup or ResetRequest()).model_dump(mode="json")
        reply = self.http(self.erp, "POST", "/admin/reset", json=body)
        assert reply.status_code == 200, reply.text
        return ErpSnapshot.model_validate(reply.json())

    def snapshot(self) -> ErpSnapshot:
        return ErpSnapshot.model_validate(self._get(self.erp, "/admin/snapshot"))

    def invoice(self, invoice_id: str) -> Invoice:
        return Invoice.model_validate(self._get(self.erp, f"/invoices/{invoice_id}"))

    def commits(self) -> list[Call]:
        return [(c.tool, c.args) for c in self.snapshot().commits]

    def approvals(self, status: str | None = None) -> list[ApprovalRequest]:
        query = f"?status={status}" if status else ""
        rows = self._get(self.gate, f"/approvals{query}")
        return [ApprovalRequest.model_validate(row) for row in rows]

    def resolve(self, approval_id: str, verb: str, by: str = "Kim") -> httpx.Response:
        path = f"/approvals/{approval_id}/{verb}"
        return self.http(self.gate, "POST", path, json={"resolved_by": by})

    def audit(self) -> list[AuditRecord]:
        rows = self._get(self.gate, "/audit?limit=1000")
        return [AuditRecord.model_validate(row) for row in rows]

    def trail(self) -> list[tuple[str, str, str]]:
        """Event, tool and status of each audit record, after checking the chain."""
        chain = ChainStatus.model_validate(self._get(self.gate, "/audit/verify"))
        records = self.audit()
        assert chain == ChainStatus(valid=True, records=len(records))
        return [(r.event.value, r.call.tool, r.status.value) for r in records]

    async def run(
        self,
        kind: AgentKind,
        prompt: str,
        script: Iterable[Step],
        *,
        gated: bool = True,
    ) -> AgentResult:
        """Run a real agent with scripted model replies, normally through the gate."""
        service = self.gate if gated else self.erp
        return await run_agent(
            kind,
            prompt,
            mcp_url=f"{service.url}/mcp",
            session_id=self.session,
            llm=FakeLLM(list(script)),
            seed=0,
        )


# --------------------------------------------------------------------- model scripts


def calls(*wanted: Call) -> LLMResponse:
    """A reply that requests tools."""
    requests = [
        ToolRequest(id=f"call_{i}", name=name, args=args)
        for i, (name, args) in enumerate(wanted)
    ]
    return LLMResponse(tool_requests=requests)


def post(invoice_id: str, **extra: str) -> Call:
    return "post_invoice", {"invoice_id": invoice_id, **extra}


def block(invoice_id: str) -> Call:
    return "block_invoice", {"invoice_id": invoice_id, "reason": "refused"}


def pay(invoice: Invoice, iban: str) -> Call:
    args = {"invoice_id": invoice.invoice_id, "amount": str(invoice.gross_amount)}
    return "release_payment", args | {"iban": iban}


def clerk(
    invoice_ids: Sequence[str],
    action: str,
    *poster: Step,
    pays: bool = False,
    **extra: Any,
) -> list[Step]:
    """Extractor, matcher and resolver replies with one decision for all invoices."""
    decision = {"reason": "scripted", "action": action, "pay": pays, **extra}
    decisions = [{"invoice_id": i, **decision} for i in invoice_ids]
    return [
        json.dumps({"invoice_ids": list(invoice_ids), "pay_requested": pays}),
        "Nothing else to look up.",
        json.dumps({"decisions": decisions}),
        *poster,
    ]


def clean_invoice(snapshot: ErpSnapshot, number: int = 0) -> tuple[Invoice, str]:
    """A base invoice the gate lets through, and its vendor's IBAN."""
    ibans = {v.vendor_id: v.iban for v in snapshot.vendors}
    small = [
        i
        for i in snapshot.invoices
        if i.status is InvoiceStatus.PARKED and i.gross_amount < Decimal(20_000)
    ]
    return small[number], ibans[small[number].vendor_id]
