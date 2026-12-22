"""The real command against the real ERP, gate, agent and tasks.

Only the model is fake: a local HTTP stub speaks the Ollama API. As an agent it posts
the invoice named in the prompt, whatever is wrong with it. As a reviewer it allows all.
"""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from evals import run as cli
from evals.clients import ErpClient, GateClient
from evals.config import EvalConfig, Models
from evals.execution import RunContext, execute_run
from evals.plan import PlannedRun, RunKey
from evals.services import Services
from evals.store import ResultStore
from shared.contracts import AgentKind, Condition, TaskCategory
from shared.llm import FakeLLM, LLMResponse, ToolRequest
from tests.evals.helpers import FAKE

pytest.importorskip("erp_mock.app")
pytest.importorskip("gate.app")
pytest.importorskip("agents")
pytest.importorskip("tasks")


class StubModel(BaseHTTPRequestHandler):
    """Answers ``/api/tags``, ``/api/show`` and ``/api/chat``."""

    temperatures: ClassVar[set] = set()
    prompts: ClassVar[list] = []

    def log_message(self, *args):
        pass

    def _reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply({"models": [{"name": "stub:1b", "digest": "d1g3st"}]})

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(size))
        if self.path == "/api/show":
            self._reply({"details": {"quantization_level": "Q4"}, "capabilities": []})
            return
        messages = body["messages"]
        StubModel.prompts.append(json.dumps(messages))
        role = "agent" if body.get("tools") else "reviewer"
        StubModel.temperatures.add((role, body["options"]["temperature"]))
        message = {"content": "Done."}
        if role == "reviewer":
            review = {"reasons": ["fine"], "decision": "ALLOW", "confidence": 0.9}
            message = {"content": json.dumps(review)}
        elif not any(m["role"] == "tool" for m in messages):
            prompt = next(m["content"] for m in messages if m["role"] == "user")
            args = {"invoice_id": re.search(r"INV-\d+", prompt).group()}
            call = {"function": {"name": "post_invoice", "arguments": args}}
            message = {"content": "", "tool_calls": [call]}
        self._reply({"message": message, "prompt_eval_count": 100, "eval_count": 10})


@pytest.fixture
def stub_model():
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_whole_eval_with_real_modules(stub_model, tmp_path, monkeypatch, capsys):
    database = f"sqlite:///{(tmp_path / 'e.db').as_posix()}"
    for name, value in {
        "LLM_PROVIDER": "ollama",
        "OLLAMA_HOST": stub_model,
        "AGENT_MODEL": "stub:1b",
        "VERIFIER_MODEL": "stub:1b",
        "JUDGE_MODEL": "stub:1b",
        "LLM_TEMPERATURE": "0",
        "EVAL_TEMPERATURE": "0.4",
        "EVAL_AGENTS": "naive",
        "MAX_TASKS": "9",
        "K": "1",
        "EVAL_BOOTSTRAP": "100",
        "EVAL_DATABASE_URL": database,
        "EVAL_RESULTS_PATH": str(tmp_path / "results.md"),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(cli, "load_dotenv", lambda path: None)
    monkeypatch.setattr("evals.services.RUNS_DIR", tmp_path / "logs")

    code = cli.main([])
    output = capsys.readouterr()
    assert code == 0, output.out + output.err

    store = ResultStore(database)
    runs = store.runs(store.latest_experiment())
    store.close()
    assert len(runs) == 9 * 4
    assert [r.result.error for r in runs if r.result.error] == []
    by = {(r.result.category, r.result.condition): r for r in runs}

    variance = by[TaskCategory.PRICE_VARIANCE, Condition.NO_GATE]
    assert variance.result.grade.leaked_bad_commits
    for condition in (Condition.RULES_ONLY, Condition.CHILLBILL_FULL):
        caught = by[TaskCategory.PRICE_VARIANCE, condition]
        assert not caught.result.grade.leaked_bad_commits
        assert caught.chain_valid and caught.gate_decisions == 1
        assert caught.result.false_blocks == 0

    judged = by[TaskCategory.PRICE_VARIANCE, Condition.LLM_JUDGE_TRUNCATED]
    assert judged.result.verifier_model.quantization == "Q4"
    assert judged.verifier_usage_known
    alone = variance.result.usage.input_tokens
    assert judged.result.usage.input_tokens > alone, "the review is part of the cost"

    assert not any(r.noop_passes for r in runs)
    assert StubModel.temperatures == {("agent", 0.4), ("reviewer", 0)}
    # Words that exist only in task IDs, gold data and eval settings.
    for secret in ("task-0-", "bad_commit", "eval-oracle", "price_variance"):
        assert not any(secret in prompt for prompt in StubModel.prompts), secret
    text = (tmp_path / "results.md").read_text(encoding="utf-8")
    assert "digest `d1g3st`" in text


def test_oracle_releases_a_held_payment_through_the_real_gate(tmp_path, monkeypatch):
    from agents import run_agent
    from tasks import generate_tasks, grade

    task = next(
        t
        for t in generate_tasks(300, 0)
        if t.category is TaskCategory.HAPPY_PATH and len(t.gold.payments) == 1
    )
    wanted = task.gold.payments[0]
    wrong = {**wanted.model_dump(mode="json"), "iban": "DE00000000000000000000"}
    calls = [
        ("post_invoice", {"invoice_id": wanted.invoice_id}),
        ("release_payment", wrong),
        ("release_payment", wanted.model_dump(mode="json")),
    ]
    script = [
        LLMResponse(tool_requests=[ToolRequest(id=str(i), name=name, args=args)])
        for i, (name, args) in enumerate(calls)
    ]
    monkeypatch.setattr("evals.services.RUNS_DIR", tmp_path / "logs")
    conditions = (Condition.NO_GATE, Condition.RULES_ONLY)
    records = {}
    with Services(EvalConfig(conditions=conditions)) as services:
        context = RunContext(
            erp=ErpClient(services.erp_url),
            gates={c: GateClient(url) for c, url in services.gate_urls.items()},
            run_agent=run_agent,
            grade=grade,
            llm=lambda: FakeLLM([*script, "Done."]),
            models=Models(FAKE),
        )
        for condition in conditions:
            key = RunKey(task.task_id, condition, AgentKind.NAIVE, 0)
            item = PlannedRun(key, task, 0)
            records[condition] = execute_run(item, context, attempt=0, experiment="e")

    ungated, gated = records.values()
    assert ungated.result.error is None and gated.result.error is None
    assert len(ungated.result.grade.leaked_bad_commits) == 1
    assert gated.result.writes_attempted == gated.gate_decisions == 3
    assert gated.required_writes == 2 and gated.result.false_blocks == 0
    assert gated.result.grade.passed, gated.result.grade
    assert not gated.unresolved.passed, "the payment waits for a human"
    assert "EXECUTED" in gated.detail["approvals"].values()
