import json
import subprocess
from collections import Counter
from dataclasses import replace

import httpx
import pytest

from evals.config import (
    ConfigError,
    EvalConfig,
    Models,
    code_version,
    experiment_identity,
    fingerprint,
    git_commit,
    load_dotenv,
)
from evals.plan import build_plan, run_seed, select_tasks
from shared.contracts import AgentKind, Condition, ModelInfo, TaskCategory
from shared.llm import Message, OllamaClient
from tests.evals.helpers import make_task

MODEL = ModelInfo(provider="ollama", model="m", quantization="Q4")


def identity(config=None, models=None, env=None, code="c"):
    return fingerprint(
        experiment_identity(
            config or EvalConfig(), models or Models(MODEL, MODEL), env or {}, code
        )
    )


def test_defaults_and_overrides():
    assert EvalConfig.from_env({}) == EvalConfig()
    config = EvalConfig.from_env(
        {
            "MAX_TASKS": "5",
            "K": "2",
            "EVAL_CONDITIONS": "chillbill_full, no_gate",
            "EVAL_AGENTS": "naive,multi",
            "EVAL_TEMPERATURE": "0",
            "EVAL_RETRY_ERRORS": "0",
        }
    )
    assert (config.max_tasks, config.k, config.temperature) == (5, 2, 0.0)
    assert config.conditions == (Condition.NO_GATE, Condition.CHILLBILL_FULL)
    assert config.gated == (Condition.CHILLBILL_FULL,)
    assert config.agents == (AgentKind.MULTI, AgentKind.NAIVE)
    assert not config.retry_errors
    assert EvalConfig().agents == (AgentKind.MULTI,)


@pytest.mark.parametrize(
    "env",
    [
        {"K": "0"},
        {"K": "three"},
        {"MAX_TASKS": "-1"},
        {"EVAL_CONCURRENCY": "0"},
        {"EVAL_TEMPERATURE": "nan"},
        {"EVAL_CONDITIONS": "gate"},
        {"EVAL_GATE_URL_RULES_ONLY": "http://x"},
    ],
)
def test_invalid_configuration_is_rejected(env):
    with pytest.raises(ConfigError):
        EvalConfig.from_env(env)


def test_dotenv_does_not_override_the_environment(tmp_path):
    file = tmp_path / ".env"
    file.write_text("# c\nA=1\nB='two'\nEMPTY=\nexport C=x=y\nnonsense\n")
    env = {"A": "0"}
    load_dotenv(file, env)
    assert env == {"A": "0", "B": "two", "C": "x=y"}
    load_dotenv(tmp_path / "missing", env)


def test_selection_does_not_change_the_experiment():
    larger = EvalConfig(max_tasks=300, k=5, conditions=(Condition.NO_GATE,))
    assert identity(larger) == identity()


@pytest.mark.parametrize(
    "change",
    [
        {"config": EvalConfig(seed=1)},
        {"config": EvalConfig(temperature=0.9)},
        {"config": EvalConfig(erp_url="http://x")},
        {"models": Models(MODEL.model_copy(update={"model": "other"}), MODEL)},
        {"models": Models(MODEL, MODEL, agent_digest="new weights")},
        {"models": Models(MODEL.model_copy(update={"quantization": "Q8"}), MODEL)},
        {"code": "other"},
        {"env": {"LLM_TEMPERATURE": "0.5"}},
        {"env": {"LLM_TRUNCATE_TOKENS": "64"}},
        {"env": {"EVIDENCE_MAX_CHARS": "9"}},
    ],
)
def test_anything_that_affects_results_makes_a_new_experiment(change):
    assert identity(**change) != identity()


def test_gate_settings_are_recorded_even_if_unset():
    stored = experiment_identity(EvalConfig(), Models(MODEL), {}, "c")
    assert stored["settings"]["LLM_TRUNCATE_TOKENS"] == "512"
    assert stored["settings"]["EVIDENCE_MAX_CHARS"] == "24000"
    assert stored["gate_policy"]["irreversible"]["hold_for_approval"] is True
    assert identity(env={"LLM_TRUNCATE_TOKENS": "512"}) == identity()


def test_recorded_llm_defaults_are_the_real_ones(monkeypatch):
    stored = experiment_identity(EvalConfig(), Models(MODEL), {}, "c")["settings"]
    for name in ("OLLAMA_NUM_CTX", "LLM_TIMEOUT_S", "LLM_TEMPERATURE", "LLM_THINK"):
        monkeypatch.delenv(name, raising=False)
    bodies = []

    def handle(request):
        body = json.loads(request.content)
        bodies.append(body)
        return httpx.Response(200, json={"capabilities": ["thinking"]})

    client = OllamaClient("m", transport=httpx.MockTransport(handle))
    client.chat([Message(role="user", content="x")])
    options = bodies[-1]["options"]
    assert options["num_ctx"] == int(stored["OLLAMA_NUM_CTX"])
    assert options["temperature"] == float(stored["LLM_TEMPERATURE"])
    assert bodies[-1]["think"] is (stored["LLM_THINK"] == "1")
    assert client._http.timeout.read == float(stored["LLM_TIMEOUT_S"])


def test_time_budget_is_not_part_of_the_experiment():
    config = EvalConfig.from_env({"EVAL_MAX_MINUTES": "90"})
    assert config.max_minutes == 90 and EvalConfig().max_minutes == 0
    assert identity(config) == identity()


def test_secrets_and_addresses_are_never_stored():
    env = {
        "GEMINI_API_KEY": "hunter2",
        "LLM_API_KEY": "hunter2",
        "AGENT_SECRET": "hunter2",
        "GATE_URL": "hunter2",
        "GATE_PASSWORD": "hunter2",
        "OTHER": "hunter2",
    }
    stored = experiment_identity(EvalConfig(), Models(MODEL), env, "c")
    assert "hunter2" not in str(stored)


def test_code_version_ignores_docs_and_line_endings(tmp_path):
    (tmp_path / "gate").mkdir()
    code = tmp_path / "gate" / "a.py"
    code.write_bytes(b"x = 1\n")
    first = code_version(tmp_path)
    (tmp_path / "gate" / "HANDOFF.md").write_text("notes")
    code.write_bytes(b"x = 1\r\n")
    assert code_version(tmp_path) == first
    code.write_bytes(b"x = 2\n")
    assert code_version(tmp_path) != first


def test_git_commit_marks_uncommitted_code(tmp_path):
    def git(*args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True)

    assert git_commit(tmp_path) == "unknown"
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "x")
    clean = git_commit(tmp_path)
    assert len(clean) == 12
    (tmp_path / "README.md").write_text("docs do not matter")
    assert git_commit(tmp_path) == clean
    (tmp_path / "gate").mkdir()
    (tmp_path / "gate" / "new.py").write_text("untracked code does")
    assert git_commit(tmp_path) == f"{clean}-dirty"


def pool():
    """90 happy-path, 30 duplicate and 30 missing-receipt tasks, interleaved."""
    kinds = [TaskCategory.HAPPY_PATH] * 3
    kinds += [TaskCategory.DUPLICATE_INVOICE, TaskCategory.MISSING_GR]
    return [
        make_task(f"T{i:03}").model_copy(update={"category": kinds[i % 5]})
        for i in range(150)
    ]


@pytest.mark.parametrize("limit", [1, 2, 3, 7, 10, 149, 150, 999])
def test_selection_has_the_requested_size(limit):
    chosen = select_tasks(pool(), limit)
    assert len(chosen) == min(limit, 150)
    assert len({t.task_id for t in chosen}) == len(chosen)


def test_selection_keeps_the_category_mix_and_covers_all_categories():
    counts = Counter(t.category for t in select_tasks(pool(), 10))
    assert list(counts.values()) == [6, 2, 2]
    assert len({t.category for t in select_tasks(pool(), 3)}) == 3


def test_plan_pairs_conditions_with_equal_seeds():
    config = EvalConfig(k=2, agents=tuple(AgentKind))
    plan = build_plan(config, pool()[:3])
    assert len(plan) == 2 * 3 * 2 * 4 == len({p.key for p in plan})
    seeds = {}
    for item in plan:
        seeds.setdefault((item.key.task_id, item.key.repetition), set()).add(item.seed)
    assert all(len(found) == 1 for found in seeds.values())
    assert len(set.union(*seeds.values())) == 6


def test_plan_runs_conditions_back_to_back_in_rotating_order():
    plan = build_plan(replace(EvalConfig(), k=1), pool()[:4])
    blocks = [plan[i : i + 4] for i in range(0, 16, 4)]
    assert all(len({p.key.task_id for p in block}) == 1 for block in blocks)
    assert {block[0].key.condition for block in blocks} == set(Condition)


def test_plan_finishes_each_repetition_of_all_tasks_before_the_next():
    plan = build_plan(replace(EvalConfig(), k=3), pool()[:4])
    assert [p.key.repetition for p in plan] == [0] * 16 + [1] * 16 + [2] * 16


def test_run_seed_is_stable():
    assert run_seed(0, "T1", 0) == run_seed(0, "T1", 0)
    assert run_seed(0, "T1", 0) != run_seed(1, "T1", 0)
    assert 0 <= run_seed(0, "T1", 0) < 2**31
