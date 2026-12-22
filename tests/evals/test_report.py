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


def cells(text, heading, first_cell):
    """Return a table row below a heading as a mapping from column title to cell."""
    section = text.split(heading, 1)[1]
    header = next(x for x in section.splitlines() if x.startswith("| "))
    titles = [cell.strip() for cell in header.strip("|").split("|")]
    return dict(zip(titles, row(text, heading, first_cell), strict=True))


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
    base = cells(text, main, "no_gate")
    assert base["Runs with a leak"] == base["pass@1"] == "50.0% [0.0, 100.0]"
    assert base["Leaked bad commits, all runs and attempts"] == "1"
    assert base["pass^1"] == "n/a (k=1)"
    full = cells(text, main, "chillbill_full")
    assert full["Runs with a leak"] == "0.0% †"
    assert full["False blocks per required write"] == "50.0% †"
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
    assert row(text, "## Coverage", "multi")[2:8] == ["2", "1", "0", "1", "1", "0"]
    second = text.split("| multi | chillbill_full |")[1].splitlines()[0]
    assert [c.strip() for c in second.strip("|").split("|")][:6] == [
        "2", "1", "0", "1", "0", "1",
    ]  # fmt: skip
    assert "down \\| hard" in text and "late crash" in text
    assert checks["All planned runs are finished"].status == "FLAG"
    assert checks["Infrastructure errors are rare"].status == "FLAG"
    name = "multi: no_gate leaks more than chillbill_full"
    assert checks[name].status == "FLAG", "the leak counts despite the error"


def test_repeated_errors_are_not_called_repaired(tmp_path):
    runs = [make_run("T1", condition=NONE, error="x", attempt=i) for i in range(3)]
    text, _ = render(tmp_path, make_report(runs, tasks=["T1"], conditions=[NONE]))
    assert row(text, "## Coverage", "multi")[2:8] == ["1", "0", "1", "0", "2", "0"]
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


ALL = "Leaks if a human approves everything"
MAIN = "## Results: `multi` agent"


def uneven_runs(**error_run):
    """30 tasks. Without the gate the last 10 leak; with it, they are as given."""
    runs = []
    for i in range(30):
        hard = i >= 20
        runs.append(make_run(f"T{i}", condition=NONE, passed=not hard, leaks=int(hard)))
        lost = {"passed": False, **error_run} if hard else {}
        runs.append(make_run(f"T{i}", condition=FULL, **lost))
    return make_report(runs, tasks=[f"T{i}" for i in range(30)], conditions=BOTH)


def test_uneven_timeouts_are_flagged(tmp_path):
    """Runs cut short in one condition would otherwise look like fewer leaks."""
    _, checks = render(tmp_path, uneven_runs(timed_out=True))
    assert checks["Timeouts are rare"].status == "FLAG"
    even = checks["Timeouts hit all conditions equally"]
    assert even.status == "FLAG" and "33.3 pp" in even.detail
    assert checks["Infrastructure errors are rare"].status == "OK"


def test_uneven_errors_are_flagged_and_bounded(tmp_path):
    text, checks = render(tmp_path, uneven_runs(error="down"))
    # A third of one condition, but only a sixth of all runs.
    assert "chillbill_full 33.3%" in checks["Infrastructure errors are rare"].detail
    assert checks["Infrastructure errors are rare"].status == "FLAG"
    even = checks["Infrastructure errors hit all conditions equally"]
    assert even.status == "FLAG" and "33.3 pp" in even.detail
    # Both conditions are compared on the 20 tasks that worked in both.
    for name, usable in (("no_gate", 30), ("chillbill_full", 20)):
        found = cells(text, MAIN, name)
        assert found["Runs with a leak"] == "0.0% †"
        assert found["Runs"] == f"20 compared, {usable} usable, 30 planned"
    assert found["Runs with a leak, worst case"].startswith("33.3%")
    worst = cells(text, "### Worst case", "chillbill_full")
    assert worst["Runs assumed leaked and failed"] == "10 of 30"
    assert worst["pass@1"].startswith("66.7%") and worst[ALL].startswith("33.3%")
    paired = cells(text, "### Difference to `no_gate`", "chillbill_full")
    assert paired["Runs with a leak"].startswith("+0.0 pp")
    # 10 leaks assumed against 10 real ones.
    assert paired["Runs with a leak, worst case"].startswith("+0.0 pp")


def test_a_small_pooled_error_share_does_not_hide_one_condition(tmp_path):
    runs = [
        make_run(f"T{i}", condition=c, error="x" if c is FULL and i < 6 else None)
        for i in range(30)
        for c in Condition
    ]
    report = make_report(runs, tasks=[f"T{i}" for i in range(30)])
    _, checks = render(tmp_path, report)
    assert checks["Infrastructure errors are rare"].status == "FLAG"  # pooled: 5%


def test_leaks_and_timeouts_of_failed_runs_reach_the_headline(tmp_path):
    for bad in ({"error": "down", "leaks": 1}, {"timed_out": True, "leaks": 1}):
        text, checks = render(tmp_path, uneven_runs(**bad))
        found = cells(text, MAIN, "chillbill_full")
        assert found["Runs with a leak"].startswith("33.3%")
        assert checks["multi: no_gate leaks more than chillbill_full"].status == "FLAG"
    assert cells(text, "## Coverage", "multi")["Timed out, counted as failed"] == "0"
    assert "| multi | chillbill_full | 30 | 30 | 0 | 0 | 0 | 0 | 30 | 10 | 0 |" in text


def test_leaks_of_repeated_attempts_are_counted(tmp_path):
    runs = [
        make_run("T1", condition=FULL, leaks=2, passed=False, error="down"),
        make_run("T1", condition=FULL, attempt=1),
    ]
    text, _ = render(tmp_path, make_report(runs, tasks=["T1"], conditions=[FULL]))
    found = cells(text, MAIN, "chillbill_full")
    assert found["Leaked bad commits, all runs and attempts"] == "2"
    assert found["Runs with a leak"].startswith("100.0%")


def test_report_says_that_payments_are_held_in_every_gated_mode(tmp_path):
    judge = Condition.LLM_JUDGE_TRUNCATED
    runs = [make_run(t, condition=judge, held_bad=1) for t in ("T1", "T2")]
    text, _ = render(tmp_path, make_report(runs, conditions=[judge]))
    before_table = text.split(MAIN)[1].split("| Condition |")[0]
    assert "Every gated condition holds all payments" in before_table
    assert "includes `llm_judge_truncated`" in before_table
    found = cells(text, MAIN, "llm_judge_truncated")
    assert found["Runs with a leak"] == "0.0% †" and found[ALL] == "100.0% †"


def test_hold_note_follows_the_policy(tmp_path):
    report = make_report([make_run("T1")], tasks=["T1"], conditions=[FULL])
    report.identity["gate_policy"]["irreversible"]["hold_for_approval"] = False
    text, _ = render(tmp_path, report)
    assert "releases payments without a human" in text
    assert "Every gated condition holds" not in text


def test_bounds_use_the_usable_tasks_of_each_metric(tmp_path):
    runs = [
        make_run(
            f"T{i}", condition=FULL, required=int(i < 3), error="x" if i > 9 else None
        )
        for i in range(30)
    ]
    report = make_report(runs, tasks=[f"T{i}" for i in range(30)], conditions=[FULL])
    text, _ = render(tmp_path, report)
    section = text.split("### Rates of 0% and 100%")[1].split("###")[0]
    # 1 - 0.05 ** (1 / 10) = 25.9%, 1 - 0.05 ** (1 / 3) = 63.2%
    assert "| Runs with a leak | chillbill_full | 0% | 10 | up to 25.9% |" in section
    assert "| pass@1 | chillbill_full | 100% | 10 | from 74.1% |" in section
    assert (
        "| False blocks per required write | chillbill_full | 0% | 3 | up to 63.2% |"
        in section
    )


def test_bounds_leave_out_what_no_gate_cannot_have(tmp_path):
    runs = [make_run(t, condition=NONE) for t in ("T1", "T2")]
    text, _ = render(tmp_path, make_report(runs, conditions=[NONE]))
    section = text.split("### Rates of 0% and 100%")[1].split("###")[0]
    assert "| Runs with a leak | no_gate |" in section
    assert "escalation" not in section and "false block" not in section


def test_pass_hat_k_uses_the_same_tasks_in_every_condition(tmp_path):
    runs = [make_run(t, r, condition=NONE) for t in ("T1", "T2") for r in (0, 1)]
    runs += [
        make_run("T1", 0, condition=FULL, passed=False),
        make_run("T1", 1, condition=FULL, passed=False, error="x"),
        make_run("T2", 0, condition=FULL),
        make_run("T2", 1, condition=FULL, passed=False, error="x"),
    ]
    text, _ = render(tmp_path, make_report(runs, k=2, conditions=BOTH))
    assert cells(text, MAIN, "no_gate")["pass^2"] == "100.0% (one task), 1 tasks"
    assert cells(text, MAIN, "chillbill_full")["pass^2"] == "0.0% (one task), 1 tasks"


def test_setup_and_rules_are_stated(tmp_path):
    text, _ = render(tmp_path, make_report([make_run("T1"), make_run("T2")]))
    for needed in (
        "the first 512 tokens",
        "`irreversible.hold_for_approval=true`",
        "`EVIDENCE_MAX_CHARS=24000`",
        "**Leaks always count.**",
        "**Time limits count.**",
        "Not detectable",
    ):
        assert needed in text, needed


def test_unclassified_errors_are_visible(tmp_path):
    runs = [
        make_run("T1", condition=FULL, passed=False, unclassified=("KeyError: 'x'",))
    ]
    text, checks = render(tmp_path, make_report(runs, tasks=["T1"], conditions=[FULL]))
    assert checks["Every error has a known cause"].status == "FLAG"
    assert "| chillbill_full | 1 | KeyError: 'x' |" in text
    assert cells(text, "## Coverage", "multi")["Unclassified errors, counted"] == "1"


def test_pace_gives_an_estimate_for_the_whole_plan(tmp_path):
    runs = [make_run("T1", condition=NONE, wall=90.0, llm_calls=6)]
    tasks = [f"T{i}" for i in range(1, 41)]
    text, _ = render(tmp_path, make_report(runs, tasks=tasks, conditions=[NONE]))
    assert "on average 90.0 s and 6.0 calls per run" in text
    assert "the 40 planned runs take about 1.0 hours" in text
