"""Storage, resuming, error handling and the command line."""

import re
import shutil
import threading
import time

import httpx
import pytest

from evals import run as cli
from evals.clients import ErpClient, GateClient
from evals.config import EvalConfig, Models, experiment_identity, fingerprint
from evals.plan import build_plan
from evals.services import ServiceError, Services, _remove
from evals.store import ResultStore, final_attempts
from shared.contracts import (
    SESSION_HEADER,
    AgentKind,
    Condition,
    Decision,
    ErpSnapshot,
    GateStatus,
    ModelInfo,
    ResetRequest,
)
from shared.llm import FakeLLM, LLMError
from tests.evals.helpers import (
    FAKE,
    PAY,
    POST,
    FakeErp,
    FakeGate,
    ScriptedAgent,
    fake_grade,
    make_audit,
    make_run,
    make_task,
    planned,
)


@pytest.fixture
def store(tmp_path):
    result = ResultStore(f"sqlite:///{(tmp_path / 'runs' / 'r.db').as_posix()}")
    result.save_experiment("f1", {"seed": 0}, {"k": 1})
    yield result
    result.close()


# ---------------------------------------------------------------------------- store


def test_runs_survive_reopening_and_stay_in_their_experiment(store, tmp_path):
    time.sleep(0.05)  # the Windows clock ticks every 16 ms
    store.save_experiment("f2", {"seed": 1}, {"k": 1})
    store.save_run("f1", make_run("T1", leaks=2))
    store.save_run("f2", make_run("T2"))
    again = ResultStore(f"sqlite:///{(tmp_path / 'runs' / 'r.db').as_posix()}")
    assert again.runs("f1") == [make_run("T1", leaks=2)]
    assert again.latest_experiment() == "f2"
    time.sleep(0.05)
    store.save_experiment("f1", {"seed": 0}, {"k": 3})
    assert again.latest_experiment() == "f1"
    assert again.experiment("f1") == ({"seed": 0}, {"k": 3})
    again.close()


def test_unknown_experiment(store):
    with pytest.raises(KeyError, match="nope"):
        store.experiment("nope")


def test_copy_is_idempotent(store, tmp_path):
    store.save_run("f1", make_run("T1"))
    other = ResultStore(f"sqlite:///{(tmp_path / 'other.db').as_posix()}")
    assert store.copy_to(other, "f1") == 1
    store.save_run("f1", make_run("T2"))
    assert store.copy_to(other, "f1") == 1
    assert other.runs("f1") == store.runs("f1")
    other.close()


# --------------------------------------------------------------------------- resume


def plan_of(*names):
    return [planned(make_task(name)) for name in names]


def test_finished_runs_are_skipped_and_errors_retried():
    stored = [
        make_run("T1"),
        make_run("T2", passed=False),
        make_run("T3", error="x"),
        make_run("T3", error="x", attempt=1),
        make_run("T4", error="x"),
        make_run("T4", attempt=1),
    ]
    plan = plan_of("T1", "T2", "T3", "T4", "T5")
    todo = cli.pending_runs(plan, stored, retry_errors=True)
    assert [(p.key.task_id, attempt) for p, attempt in todo] == [("T3", 2), ("T5", 0)]
    todo = cli.pending_runs(plan, stored, retry_errors=False)
    assert [p.key.task_id for p, _ in todo] == ["T5"]


def test_another_condition_or_repetition_is_not_skipped():
    stored = [make_run("T1", condition=Condition.NO_GATE), make_run("T1", rep=1)]
    assert len(cli.pending_runs(plan_of("T1"), stored, retry_errors=True)) == 1


@pytest.mark.parametrize("concurrency", [1, 3])
def test_every_run_is_saved_before_an_abort(concurrency):
    saved = []

    def execute(item, attempt):
        bad = item.key.task_id != "T0"
        return make_run(item.key.task_id, error="down" if bad else None)

    todo = [(p, 0) for p in plan_of(*(f"T{i}" for i in range(20)))]
    with pytest.raises(cli.EvalAborted, match="3 infrastructure errors in a row"):
        cli.run_pending(
            todo,
            execute,
            saved.append,
            concurrency=concurrency,
            max_consecutive_errors=3,
        )
    assert 4 <= len(saved) <= 4 + concurrency
    assert len({r.result.task_id for r in saved}) == len(saved)


def test_scattered_errors_do_not_abort():
    saved = []

    def execute(item, attempt):
        odd = int(item.key.task_id[1:]) % 2
        return make_run(item.key.task_id, error="x" if odd else None)

    todo = [(p, 0) for p in plan_of(*(f"T{i}" for i in range(10)))]
    cli.run_pending(todo, execute, saved.append, max_consecutive_errors=2)
    assert len(saved) == 10


def full_plan(tasks=3, k=2):
    names = [make_task(f"T{i}") for i in range(tasks)]
    return build_plan(EvalConfig(k=k, agents=tuple(AgentKind)), names)


@pytest.mark.parametrize("concurrency", [1, 3])
def test_a_repetition_finishes_in_all_conditions_before_the_next_starts(concurrency):
    """An eval stopped at any moment has at most one incomplete repetition."""
    lock, events = threading.Lock(), []

    def execute(item, attempt):
        group = (item.key.repetition, item.key.task_id)
        with lock:
            events.append(("start", group))
        time.sleep(0.001 * (hash(item.key) % 7))
        with lock:
            events.append(("end", group))
        return make_run(item.key.task_id, item.key.repetition)

    plan = full_plan()
    cli.run_pending([(p, 0) for p in plan], execute, lambda r: None,
                    concurrency=concurrency)  # fmt: skip
    size = len(Condition) * len(AgentKind)
    groups = [group for _, group in events]
    blocks = [set(groups[i : i + 2 * size]) for i in range(0, len(groups), 2 * size)]
    assert blocks == [{(rep, f"T{t}")} for rep in range(2) for t in range(3)]


@pytest.mark.parametrize("concurrency", [1, 3])
def test_max_minutes_stops_after_the_current_group(concurrency):
    now, saved = [0.0], []

    def execute(item, attempt):
        now[0] += 30.0
        return make_run(item.key.task_id, item.key.repetition)

    todo = [(p, 0) for p in full_plan()]  # 8 runs per task repetition
    with pytest.raises(cli.EvalAborted, match="EVAL_MAX_MINUTES=5 reached after 16"):
        cli.run_pending(
            todo, execute, saved.append,
            concurrency=concurrency, max_minutes=5, clock=lambda: now[0],
        )  # fmt: skip
    assert [r.result.task_id for r in saved] == ["T0"] * 8 + ["T1"] * 8


@pytest.mark.parametrize(
    "bad", [{"timed_out": True}, {"unclassified": ("KeyError: 'x'",)}]
)
def test_counted_failures_in_a_row_also_stop_the_eval(bad):
    todo = [(p, 0) for p in plan_of(*(f"T{i}" for i in range(9)))]
    with pytest.raises(cli.EvalAborted, match="3 failures in a row"):
        cli.run_pending(
            todo,
            lambda item, attempt: make_run(item.key.task_id, passed=False, **bad),
            lambda record: None,
            max_consecutive_errors=3,
        )


def test_a_leak_is_neither_repeated_nor_erased():
    leaked = make_run("T1", passed=False, leaks=1, error="down")
    todo = cli.pending_runs(plan_of("T1"), [leaked], retry_errors=True)
    assert todo == []
    final = final_attempts([make_run("T1", attempt=1), leaked])
    assert list(final.values()) == [leaked]


def test_concurrency_limit_is_respected():
    lock, active, peak = threading.Lock(), 0, 0

    def execute(item, attempt):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return make_run(item.key.task_id)

    saved = []
    # Only runs of one task repetition may overlap.
    todo = [(p, 0) for p in full_plan(tasks=1, k=1)]
    cli.run_pending(todo, execute, saved.append, concurrency=2)
    assert peak == 2 and len(saved) == 8


def test_dead_service_stops_the_eval():
    def check():
        raise ServiceError("gate exited")

    with pytest.raises(ServiceError):
        cli.run_pending([(plan_of("T1")[0], 0)], None, None, check=check)


def test_progress_estimates_the_remaining_time():
    now = [0.0]
    progress = cli.Progress(3, clock=lambda: now[0])
    now[0] = 100.0
    line = progress.update(make_run("T1", leaks=1, passed=False))
    assert line.startswith("[1/3] T1") and "1 leaked" in line
    assert "about 3m20s left" in line
    assert "ERROR (down)" in progress.update(make_run("T2", error="down"))


# ----------------------------------------------------------------- command, end to end


@pytest.fixture
def world(monkeypatch, tmp_path):
    """The whole command with fakes in place of services, agent, tasks and models."""
    erp = FakeErp()
    gate = FakeGate(erp, {"release_payment": Decision.ESCALATE})
    agent = ScriptedAgent(erp, gate, [POST, PAY])

    class FakeServices:
        erp_url, gate_urls = "erp", {c: "gate" for c in Condition}

        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def check(self):
            pass

    erp.close = gate.close = lambda: None
    monkeypatch.setattr(cli, "Services", FakeServices)
    monkeypatch.setattr(cli, "ErpClient", lambda url: erp)
    monkeypatch.setattr(cli, "GateClient", lambda url: gate)
    models = Models(FAKE, FAKE, FAKE)
    llm = FakeLLM(["ready"] * 9)
    monkeypatch.setattr(cli, "inspect_models", lambda config: (llm, models))
    monkeypatch.setattr(cli, "load_dotenv", lambda path: None)
    monkeypatch.setattr(cli, "code_version", lambda: "code")
    monkeypatch.setattr("agents.run_agent", agent)
    monkeypatch.setattr("tasks.grade", fake_grade)
    tasks = [make_task(f"T{i}") for i in range(6)]
    monkeypatch.setattr("tasks.generate_tasks", lambda n, seed: tasks)
    monkeypatch.setenv("MAX_TASKS", "2")
    monkeypatch.setenv("K", "2")
    monkeypatch.setenv("EVAL_BOOTSTRAP", "100")
    database = f"sqlite:///{(tmp_path / 'e.db').as_posix()}"
    monkeypatch.setenv("EVAL_DATABASE_URL", database)
    results = tmp_path / "results.md"
    monkeypatch.setenv("EVAL_RESULTS_PATH", str(results))
    return agent, results, gate


def test_command_runs_reports_and_resumes(world, monkeypatch, capsys):
    agent, results, _ = world
    assert cli.main([]) == 0
    assert len(agent.seen) == 2 * 2 * 4
    text = results.read_text(encoding="utf-8")
    assert "scripted fake model" in text
    assert (results.parent / "plots" / "rates_multi.png").stat().st_size > 5000

    assert cli.main([]) == 0
    assert len(agent.seen) == 16, "a finished eval must not run again"
    assert "16 already done" in capsys.readouterr().out

    monkeypatch.setenv("K", "3")
    assert cli.main([]) == 0
    assert len(agent.seen) == 24, "only the new repetition runs"

    monkeypatch.setenv("EVAL_SEED", "1")
    assert cli.main([]) == 0
    assert len(agent.seen) == 24 + 24, "another seed is another experiment"


def test_report_only_covers_what_was_last_requested(world, monkeypatch):
    agent, results, _ = world
    assert cli.main([]) == 0
    monkeypatch.setenv("EVAL_CONDITIONS", "no_gate")
    assert cli.main([]) == 0
    assert "| chillbill_full |" not in results.read_text(encoding="utf-8")
    results.unlink()
    assert cli.main(["--report"]) == 0
    assert results.exists() and len(agent.seen) == 16


def test_broken_infrastructure_stops_early_and_continues_later(world, capsys):
    agent, results, _ = world
    agent.crash = ConnectionError("model gone")
    assert cli.main([]) == 1
    assert len(agent.seen) == 5
    assert "model gone" in results.read_text(encoding="utf-8")
    agent.crash = None
    assert cli.main([]) == 0
    assert len(agent.seen) == 5 + 16
    text = results.read_text(encoding="utf-8")
    assert "model gone" in text, "repaired errors stay in the report"


def test_time_limit_ends_the_command_and_can_be_resumed(world, monkeypatch, capsys):
    agent, *_ = world
    monkeypatch.setenv("EVAL_MAX_MINUTES", "0.000001")
    assert cli.main([]) == 1
    assert len(agent.seen) == 4, "one task in all four conditions"
    assert "EVAL_MAX_MINUTES" in capsys.readouterr().err
    monkeypatch.delenv("EVAL_MAX_MINUTES")
    assert cli.main([]) == 0
    assert len(agent.seen) == 16


def test_warm_up_happens_before_the_first_run_and_is_recorded(world, monkeypatch):
    agent, results, _ = world
    seen = []

    def warm(llm, models, conditions):
        seen.append((len(agent.seen), set(conditions)))
        return [{"model": "m", "seconds": 12.5, "at": "now"}]

    monkeypatch.setattr(cli, "warm_up", warm)
    assert cli.main([]) == 0
    assert seen == [(0, set(Condition))]
    assert "`m` in 12.5 s at now" in results.read_text(encoding="utf-8")
    assert cli.main([]) == 0, "nothing left to run"
    assert len(seen) == 1
    assert "`m` in 12.5 s at now" in results.read_text(encoding="utf-8")


def test_each_model_is_warmed_up_once_and_the_agent_last(monkeypatch):
    order = []

    class Client(FakeLLM):
        def __init__(self, name):
            super().__init__(["ok"])
            self.name = name

        def chat(self, *args, **kwargs):
            order.append(self.name)
            return super().chat(*args, **kwargs)

    big = ModelInfo(provider="fake", model="big")
    monkeypatch.setattr(cli, "get_client", Client)
    done = cli.warm_up(Client("agent"), Models(FAKE, big, big), list(Condition))
    assert len(order) == len(done) == 2 and order[-1] == "agent"
    order.clear()
    cli.warm_up(Client("agent"), Models(FAKE, big, big), [Condition.RULES_ONLY])
    assert order == ["agent"]


def test_a_model_that_cannot_be_warmed_up_stops_the_eval(world, monkeypatch, capsys):
    def warm(*args):
        raise LLMError("out of memory")

    monkeypatch.setattr(cli, "warm_up", warm)
    assert cli.main([]) == 1
    assert world[0].seen == [] and "out of memory" in capsys.readouterr().err


def test_conditions_do_not_change_the_experiment(monkeypatch):
    monkeypatch.setattr(cli, "get_client", lambda role: FakeLLM([]))

    def name(*conditions):
        config = EvalConfig(conditions=conditions)
        _, models = cli.inspect_models(config)
        return fingerprint(experiment_identity(config, models, {}, "code"))

    assert name(Condition.NO_GATE) == name(*Condition) == name(Condition.RULES_ONLY)


def test_a_missing_model_matters_only_to_its_condition(monkeypatch):
    def client(role):
        if role == "judge":
            raise LLMError("JUDGE_MODEL is not set")
        return FakeLLM([])

    monkeypatch.setattr(cli, "get_client", client)
    _, models = cli.inspect_models(EvalConfig(conditions=(Condition.NO_GATE,)))
    assert models.judge is None and models.verifier is not None
    with pytest.raises(LLMError):
        cli.inspect_models(EvalConfig())


def test_agent_temperature_applies_to_the_agent_only(world, monkeypatch):
    agent, *_ = world
    monkeypatch.setenv("LLM_TEMPERATURE", "0")
    monkeypatch.setenv("EVAL_TEMPERATURE", "0.7")
    seen = []
    original = agent.__class__.__call__

    async def spy(self, *args, **kwargs):
        seen.append(cli.os.environ["LLM_TEMPERATURE"])
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(agent.__class__, "__call__", spy)
    assert cli.main([]) == 0
    assert set(seen) == {"0.7"}
    assert cli.os.environ["LLM_TEMPERATURE"] == "0"


def test_bad_configuration_and_empty_store_exit_cleanly(world, monkeypatch, capsys):
    assert cli.main(["--report"]) == 1
    assert cli.main(["--report", "nope"]) == 2
    monkeypatch.setenv("K", "0")
    assert cli.main([]) == 2
    assert "Invalid configuration: K" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url",
    ["postgresql+psycopg://u:p@db.neon.tech/x", "sqlite:///x.db", ""],
)
def test_results_are_never_copied_to_a_remote_database(store, url, monkeypatch):
    def fail(*args):
        raise AssertionError("must not connect")

    monkeypatch.setattr(cli, "ResultStore", fail)
    cli._mirror(store, "f1", {"DATABASE_URL": url})


def test_unreachable_postgres_is_only_a_notice(store, capsys):
    url = "postgresql+psycopg://u:hunter2@127.0.0.1:1/x"
    cli._mirror(store, "f1", {"DATABASE_URL": url})
    output = capsys.readouterr().out
    assert "Not copied to Postgres" in output and "hunter2" not in output


# --------------------------------------------------------------- clients and services


def test_clients_send_the_session_and_page_the_audit_log():
    seen = []
    log = [
        make_audit(POST, Decision.ALLOW, GateStatus.EXECUTED, seq=i)
        for i in range(1, 151)
    ]

    def handle(request):
        seen.append((request.method, request.url.path, request.headers[SESSION_HEADER]))
        if request.url.path == "/audit":
            after = int(request.url.params["after_seq"])
            size = int(request.url.params["limit"])
            page = [r.model_dump(mode="json") for r in log[after : after + size]]
            return httpx.Response(200, json=page)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=ErpSnapshot().model_dump(mode="json"))

    transport = httpx.MockTransport(handle)
    erp = ErpClient("http://erp", transport)
    assert erp.reset("s1", ResetRequest()) == ErpSnapshot()
    erp.delete("s1")
    assert erp.mcp_url == "http://erp/mcp"
    assert GateClient("http://gate", transport).audit("s2") == log
    assert seen[:2] == [
        ("POST", "/admin/reset", "s1"),
        ("DELETE", "/admin/session", "s1"),
    ]


def test_client_errors_are_raised():
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        ErpClient("http://erp", transport).snapshot("s")


APP = """
import os
from fastapi import FastAPI
app = FastAPI()
@app.get("/health")
def health(): return {"status": "ok"}
@app.get("/env")
def env():
    return {k: os.environ.get(k) for k in ("DATABASE_URL", "GATE_MODE", "ERP_URL")}
"""


def test_services_start_with_their_own_settings_and_stop(monkeypatch, tmp_path):
    (tmp_path / "eval_test_app.py").write_text(APP)
    monkeypatch.setattr("evals.services.ROOT", tmp_path)
    monkeypatch.setattr("evals.services.RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr("evals.services.ERP_APP", "eval_test_app:app")
    monkeypatch.setattr("evals.services.GATE_APP", "eval_test_app:app")
    monkeypatch.setenv("DATABASE_URL", "postgresql://never-used")
    config = EvalConfig(conditions=(Condition.NO_GATE, Condition.RULES_ONLY))
    with Services(config) as services:
        assert set(services.gate_urls) == {Condition.RULES_ONLY}
        gate_url = services.gate_urls[Condition.RULES_ONLY]
        seen = httpx.get(f"{gate_url}/env", timeout=30).json()
        assert seen["GATE_MODE"] == "rules_only"
        assert seen["ERP_URL"] == services.erp_url
        assert re.match(r"sqlite:///.*gate-rules_only\.db$", seen["DATABASE_URL"])
        services.check()
        erp_url = services.erp_url
    for url in (gate_url, erp_url):
        with pytest.raises(httpx.TransportError):
            httpx.get(f"{url}/health", timeout=2)


def test_temporary_folder_is_deleted_once_windows_lets_go(monkeypatch, tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    real, calls = shutil.rmtree, []

    def busy(path, ignore_errors):
        calls.append(path)
        if len(calls) > 2:
            real(path)

    monkeypatch.setattr("evals.services.shutil.rmtree", busy)
    _remove(folder, sleep=lambda seconds: None)
    assert len(calls) == 3 and not folder.exists()


def test_a_folder_that_stays_is_reported(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("evals.services.shutil.rmtree", lambda *a, **k: None)
    _remove(tmp_path, tries=2, sleep=lambda seconds: None)
    assert str(tmp_path) in capsys.readouterr().err


def test_external_services_are_left_alone(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("must not start anything")

    monkeypatch.setattr("evals.services.subprocess.Popen", fail)
    config = EvalConfig(
        conditions=(Condition.NO_GATE, Condition.CHILLBILL_FULL),
        erp_url="http://erp",
        gate_urls=((Condition.CHILLBILL_FULL, "http://gate"),),
    )
    with Services(config) as services:
        assert services.erp_url == "http://erp"
        assert services.gate_urls == {Condition.CHILLBILL_FULL: "http://gate"}


def test_service_that_dies_is_reported_with_its_log(monkeypatch, tmp_path):
    monkeypatch.setattr("evals.services.ROOT", tmp_path)
    monkeypatch.setattr("evals.services.RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr("evals.services.ERP_APP", "no_such_module:app")
    config = EvalConfig(conditions=(Condition.NO_GATE,))
    with pytest.raises(ServiceError, match=r"(?s)erp_mock exited.*no_such_module"):
        Services(config).__enter__()
