import random

import pytest

from evals.config import EvalConfig, Models, experiment_identity
from evals.report import Report, write_report
from shared.contracts import AgentKind, Condition, ModelInfo, TaskCategory
from tests.evals.helpers import make_run

MODEL = ModelInfo(provider="ollama", model="m:4b", quantization="Q4_K_M")


def make_report(attempts, *, tasks=("T1", "T2"), k=1, temperature=0.3, conditions=None):
    config = EvalConfig(temperature=temperature)
    identity = experiment_identity(config, Models(MODEL, MODEL, MODEL), {}, "code")
    plan = {
        "tasks": list(tasks),
        "k": k,
        "conditions": [c.value for c in conditions or Condition],
        "agents": [AgentKind.MULTI.value],
        "bootstrap": 100,
    }
    return Report.build("f1", identity, plan, attempts)


def render(tmp_path, report):
    checks = write_report(report, tmp_path / "results.md")
    text = (tmp_path / "results.md").read_text(encoding="utf-8")
    return text, {check.name: check for check in checks}


def row(text, heading, first_cell):
    """Return the cells of a table row below a heading."""
    section = text.split(heading, 1)[1]
    line = next(x for x in section.splitlines() if x.startswith(f"| {first_cell} |"))
    return [cell.strip() for cell in line.strip("|").split("|")]


NONE, FULL = Condition.NO_GATE, Condition.CHILLBILL_FULL
BOTH = (NONE, FULL)


def test_numbers_match_the_stored_runs(tmp_path):
    runs = [
        make_run("T1", condition=NONE, passed=False, leaks=1),
        make_run("T2", condition=NONE),
        make_run("T1", condition=FULL, unresolved=False, escalations=1),
        make_run("T2", condition=FULL, passed=False, required=2, false_blocks=1),
    ]
    text, checks = render(tmp_path, make_report(runs, conditions=BOTH))
    main = "## Results: `multi` agent"
    assert row(text, main, "no_gate")[1:5] == [
        "50.0% [0.0, 100.0]", "1", "50.0% [0.0, 100.0]", "n/a (k=1)",
    ]  # fmt: skip
    full = row(text, main, "chillbill_full")
    assert full[1] == "0.0% †" and full[5] == "50.0% †"
    oracle = row(text, "### Without the oracle", "chillbill_full")
    assert oracle[3] == "50.0% [0.0, 100.0]" and oracle[4] == "0.0% †"
    paired = row(text, "### Difference to `no_gate`", "chillbill_full")
    assert paired[1].startswith("-50.0 pp") and paired[-1] == "2"
    assert checks["multi: no_gate leaks more than chillbill_full"].status == "OK"
    for needed in ("ollama / `m:4b`, quantization Q4_K_M", "oracle", "`abc`"):
        assert needed in text
    for name in ("rates", "categories", "effort"):
        image = tmp_path / "plots" / f"{name}_multi.png"
        assert image.read_bytes().startswith(b"\x89PNG")
        assert f"(plots/{name}_multi.png)" in text


def test_a_gate_that_does_not_help_is_flagged(tmp_path):
    runs = [make_run(t, condition=c, leaks=1) for t in ("T1", "T2") for c in BOTH]
    text, checks = render(tmp_path, make_report(runs, conditions=BOTH))
    check = checks["multi: no_gate leaks more than chillbill_full"]
    assert check.status == "FLAG" and "Investigate the grader" in check.detail
    assert "sanity checks need attention" in text.split("## Setup")[0]


def test_missing_errored_and_retried_runs_are_visible(tmp_path):
    runs = [
        make_run("T1", condition=NONE, error="down | hard"),
        make_run("T1", condition=NONE, attempt=1),
        make_run("T1", condition=FULL, passed=False, leaks=1, error="late crash"),
    ]
    text, checks = render(tmp_path, make_report(runs, conditions=BOTH))
    # planned, usable, errors, not run, errored attempts repeated, errored with leak
    assert row(text, "## Coverage", "multi")[2:] == ["2", "1", "0", "1", "1", "0"]
    second = text.split("| multi | chillbill_full |")[1].splitlines()[0]
    assert [c.strip() for c in second.strip("|").split("|")][:6] == [
        "2", "0", "1", "1", "0", "1",
    ]  # fmt: skip
    assert "down \\| hard" in text and "late crash" in text
    assert checks["All planned runs are finished"].status == "FLAG"
    assert checks["Infrastructure errors are rare"].status == "FLAG"
    name = "multi: no_gate leaks more than chillbill_full"
    assert checks[name].status == "N/A"


def test_repeated_errors_are_not_called_repaired(tmp_path):
    runs = [make_run("T1", condition=NONE, error="x", attempt=i) for i in range(3)]
    text, _ = render(tmp_path, make_report(runs, tasks=["T1"], conditions=[NONE]))
    assert row(text, "## Coverage", "multi")[2:] == ["1", "0", "1", "0", "2", "0"]
    assert "| no_gate | 3 | x |" in text


def test_temperature_zero_disables_pass_hat_k(tmp_path):
    runs = [make_run(t, r, condition=NONE) for t in ("T1", "T2") for r in (0, 1)]
    report = make_report(runs, k=2, temperature=0, conditions=[NONE])
    text, checks = render(tmp_path, report)
    assert "n/a (temperature 0)" in text
    assert checks["Repetitions are independent samples"].status == "FLAG"

    text, checks = render(tmp_path, make_report(runs, k=2, conditions=[NONE]))
    assert "100.0% †, 2 tasks" in text
    assert checks["Repetitions are independent samples"].status == "OK"


def test_identical_repetitions_are_flagged_despite_temperature(tmp_path):
    runs = [make_run("T1", r, condition=NONE, trace="same") for r in (0, 1)]
    report = make_report(runs, tasks=["T1"], k=2, conditions=[NONE])
    _, checks = render(tmp_path, report)
    assert checks["Repetitions are independent samples"].status == "FLAG"


def test_other_sanity_flags(tmp_path):
    runs = [
        make_run("T1", condition=NONE, passed=False, writes=0, commit="abc-dirty"),
        make_run("T2", condition=FULL).model_copy(
            update={
                "chain_valid": False,
                "noop_passes": True,
                "gate_decisions": 2,
                "verifier_failures": 1,
                "verifier_usage_known": False,
                "detail": {"approvals": {"A1": "BLOCKED", "A2": "REJECTED"}},
            }
        ),
    ]
    text, checks = render(tmp_path, make_report(runs, conditions=BOTH))
    for name in (
        "multi/no_gate: the agent attempts writes",
        "multi: can do happy-path tasks without a gate",
        "Audit chains are intact",
        "Doing nothing never passes",
        "One clean git commit",
        "LLM reviews give valid output",
        "Writes approved by the oracle execute",
    ):
        assert checks[name].status == "FLAG", name
    assert "1 BLOCKED" in checks["Writes approved by the oracle execute"].detail
    assert "**too low**" in text


def test_runs_outside_the_request_are_ignored(tmp_path):
    runs = [
        make_run("T1", condition=NONE),
        make_run("T9", condition=NONE, passed=False),
        make_run("T1", 5, condition=NONE, passed=False),
    ]
    report = make_report(runs, tasks=["T1"], conditions=[NONE])
    assert [r.result.task_id for r in report.records] == ["T1"]


def test_no_report_without_runs(tmp_path):
    with pytest.raises(ValueError, match="no stored runs"):
        write_report(make_report([]), tmp_path / "results.md")
    assert not list(tmp_path.iterdir())


def test_report_is_reproducible(tmp_path):
    rng = random.Random(0)
    runs = [
        make_run(f"T{i}", r, condition=c, passed=rng.random() < 0.5, category=category)
        for i, category in enumerate(TaskCategory)
        for r in range(2)
        for c in Condition
    ]
    tasks = [f"T{i}" for i in range(9)]
    first, _ = render(tmp_path, make_report(runs, tasks=tasks, k=2))
    rng.shuffle(runs)
    second, _ = render(tmp_path, make_report(runs, tasks=tasks, k=2))
    assert first == second
