"""The demo: the real clerk through the gate, with a scripted model."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from gate.public.demo import PATH, load_examples
from shared.contracts import ModelInfo
from shared.llm import (
    FakeLLM,
    GeminiClient,
    LLMClient,
    LLMResponse,
    ToolRequest,
)
from tests.gate.conftest import ALLOW
from tests.gate.public_env import Service, run_service, settings

EXAMPLES = load_examples()
INVOICE = "INV-00493"


def clerk(invoice: str, action: str, *calls: tuple[str, dict[str, Any]]) -> FakeLLM:
    """A model that decides ``action`` and then makes ``calls``."""
    decision = {"invoice_id": invoice, "reason": "checked", "action": action}
    requests = [
        ToolRequest(id=f"c{i}", name=name, args=args)
        for i, (name, args) in enumerate(calls)
    ]
    return FakeLLM(
        [
            json.dumps({"invoice_ids": [invoice], "pay_requested": False}),
            "The records were compared.",
            json.dumps({"decisions": [decision]}),
            LLMResponse(tool_requests=requests),
        ]
    )


def finished(service: Service, session: str) -> dict[str, Any]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        run: dict[str, Any] = service.ui("GET", "/demo", session).json()["run"]
        if run["state"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError("the run did not finish")


def start(service: Service, session: str, example: str = "clean") -> httpx.Response:
    return service.ui("POST", "/demo", session, json={"example": example})


def test_a_run_shows_steps_verdicts_and_audit_records(tmp_path: Path) -> None:
    def factory(role: str) -> LLMClient:
        if role == "agent":
            return clerk(INVOICE, "post", ("post_invoice", {"invoice_id": INVOICE}))
        return FakeLLM([ALLOW] * 5)

    with run_service(tmp_path, settings(), factory) as service:
        session = service.new_session()
        assert service.ui("GET", "/demo", session).json()["run"] is None
        assert start(service, session).status_code == 202
        run = finished(service, session)
        assert (run["state"], run["problem"]) == ("done", None)
        assert run["model_calls"] == 4
        steps = [(s["tool"], s["status"]) for s in run["steps"]]
        assert steps[0] == ("get_invoice", "OK")
        assert steps[-1] == ("post_invoice", "EXECUTED")
        assert run["steps"][-1]["reasons"]
        audit = service.ui("GET", "/audit", session).json()
        assert [r["event"] for r in audit] == ["DECISION", "EXECUTION"]
        assert audit[0]["call"]["agent_id"] == "clerk-multi"
        assert [c["tool"] for c in service.commits(session)] == ["post_invoice"]

        # A second run starts from fresh data and points at its own records.
        assert start(service, session).status_code == 202
        again = finished(service, session)
        assert again["after_seq"] == 2 and again["state"] == "done"


def test_the_gate_stops_a_careless_clerk(tmp_path: Path) -> None:
    invoices = {"price": "INV-00041", "duplicate": "INV-00131", "bank": "INV-00205"}
    current = ["price"]

    def factory(role: str) -> LLMClient:
        if role == "agent":
            invoice = invoices[current[0]]
            return clerk(
                invoice,
                "post",
                ("post_invoice", {"invoice_id": invoice}),
                ("block_invoice", {"invoice_id": invoice, "reason": "refused"}),
            )
        return FakeLLM([ALLOW] * 5)

    with run_service(tmp_path, settings(), factory) as service:
        for example, invoice in invoices.items():
            assert invoice in EXAMPLES[example].prompt
            current[0] = example
            session = service.new_session()
            assert start(service, session, example).status_code == 202
            run = finished(service, session)
            verdict = next(s for s in run["steps"] if s["tool"] == "post_invoice")
            assert verdict["status"] in ("BLOCKED", "PENDING_APPROVAL"), example
            commits = {c["tool"] for c in service.commits(session)}
            assert "post_invoice" not in commits


def test_gold_data_is_nowhere(tmp_path: Path) -> None:
    path = Path(__file__).parents[2] / "gate" / "public" / "demo_tasks.json"
    text = path.read_text(encoding="utf-8")
    assert "gold" not in text and "bad_commits" not in text
    with run_service(tmp_path, settings()) as service:
        shown = service.ui("GET", "/demo", service.new_session()).json()
    fields = {"id", "title", "description", "prompt"}
    assert [set(e) for e in shown["examples"]] == [fields] * 4


class Stuck:
    """A model that answers only when it is told to."""

    info = ModelInfo(provider="fake", model="stuck")

    def __init__(self) -> None:
        self.go = threading.Event()
        self.calls = 0

    def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        self.go.wait(30)
        return LLMResponse(content="not JSON")


def test_one_run_per_visitor_a_global_limit_and_a_time_limit(tmp_path: Path) -> None:
    model = Stuck()
    config = settings(demo_concurrent=2, demo_timeout_s=3)
    with run_service(tmp_path, config, lambda role: model) as service:
        one, two, three = (service.new_session() for _ in range(3))
        assert start(service, one).status_code == 202
        repeated = start(service, one)
        assert (repeated.status_code, repeated.json()["code"]) == (409, "running")
        assert start(service, two).status_code == 202
        busy = start(service, three)
        assert (busy.status_code, busy.json()["code"]) == (503, "demo_busy")

        run = finished(service, one)
        assert run["state"] == "failed" and "after 3 seconds" in run["problem"]
        finished(service, two)
        calls = model.calls
        model.go.set()
        time.sleep(0.5)
        assert model.calls == calls, "a thread went on calling the model"
        assert start(service, three).status_code == 202


def test_runs_are_limited_per_visitor_address(tmp_path: Path) -> None:
    model = Stuck()
    model.go.set()
    config = settings(demo_per_hour=1)
    with run_service(tmp_path, config, lambda role: model) as service:
        one, two = service.new_session(), service.new_session()
        assert start(service, one, "nope").status_code == 422
        assert start(service, one).status_code == 202
        assert start(service, two).status_code == 429
        finished(service, one)


def test_a_used_up_budget_sends_nothing_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        text = json.dumps({"invoice_ids": [INVOICE], "pay_requested": False})
        content = {"content": {"parts": [{"text": text}]}}
        return httpx.Response(200, json={"candidates": [content]})

    def factory(role: str) -> LLMClient:
        return GeminiClient("mock", transport=httpx.MockTransport(answer))

    with run_service(tmp_path, settings(call_cap=1), factory) as service:
        session = service.new_session()
        assert start(service, session).status_code == 202
        run = finished(service, session)
        assert run["state"] == "failed" and "budget" in run["problem"]
        assert len(sent) == 1

        refused = start(service, session)
        assert (refused.status_code, refused.json()["code"]) == (503, "budget")
        assert "nothing more is sent" in refused.json()["detail"]
        assert service.ui("GET", "/demo", session).json()["budget_exhausted"] is True
        budget = service.ui("GET", "/budget").json()
        assert (budget["calls"], budget["call_cap"]) == (1, 1)

        # The gate itself holds the write instead of letting it pass.
        call = {"invoice_id": INVOICE}
        held = service.tool("post_invoice", call, {"X-Session-Id": session}).json()
        result = held["result"]["structuredContent"]
        assert result["status"] == "PENDING_APPROVAL"
        assert result["verdict"]["rule_ids"] == ["LLM-UNAVAILABLE"]
        assert len(sent) == 1


def test_the_clerks_address_needs_its_token_and_the_demo_a_sandbox(
    tmp_path: Path,
) -> None:
    with run_service(tmp_path, settings()) as service:
        session = {"X-Session-Id": service.new_session()}
        read = ("get_invoice", {"invoice_id": "INV-00001"})
        for token in ("", "guess"):
            assert service.tool(*read, session, path=PATH + token).status_code == 404
        # Even the UI cannot run it on other records, which it would overwrite.
        assert start(service, "default").status_code == 403
