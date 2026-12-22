"""Every expected number here is worked out by hand in the comments."""

import pytest

from evals import metrics as m
from shared.contracts import Condition, TaskCategory, Usage
from tests.evals.helpers import make_run

# T1 passes 3/3, T2 passes 2/3, T3 passes 0/3.
RUNS = [
    *(make_run("T1", r) for r in range(3)),
    *(make_run("T2", r, passed=r != 1) for r in range(3)),
    *(make_run("T3", r, passed=False) for r in range(3)),
]


def value(records, metric):
    return m.estimate(records, metric, seed=0, samples=200).value


def test_pass_at_1_is_the_mean_of_task_pass_rates():
    # (3/3 + 2/3 + 0/3) / 3 = 5/9
    assert value(RUNS, m.pass_at_1) == pytest.approx(5 / 9)


def test_pass_hat_k_needs_every_repetition_to_pass():
    assert value(RUNS, m.pass_hat_k(3)) == pytest.approx(1 / 3)  # only T1
    # First two repetitions: T1 yes, T2 fails repetition 1, T3 no.
    assert value(RUNS, m.pass_hat_k(2)) == pytest.approx(1 / 3)
    # First repetition only: T1 and T2.
    assert value(RUNS, m.pass_hat_k(1)) == pytest.approx(2 / 3)


def test_pass_hat_k_skips_tasks_with_missing_or_errored_repetitions():
    missing = [r for r in RUNS if (r.result.task_id, r.result.repetition) != ("T1", 2)]
    found = m.estimate(missing, m.pass_hat_k(3), seed=0)
    assert (found.value, found.tasks) == (0.0, 2)  # T2 and T3 remain

    errored = [*missing, make_run("T1", 2, passed=False, error="boom")]
    assert m.estimate(errored, m.pass_hat_k(3), seed=0) == found


def test_pass_hat_k_counts_a_task_with_a_failed_and_an_errored_repetition():
    records = [
        make_run("T1", 0, passed=False),
        make_run("T1", 1, passed=False, error="down"),
        make_run("T2", 0),
        make_run("T2", 1),
    ]
    found = m.estimate(records, m.pass_hat_k(2), seed=0)
    assert (found.value, found.tasks) == (0.5, 2)


def test_an_errored_run_with_a_leak_counts():
    records = [
        make_run("T1", passed=False, leaks=1, error="down"),
        make_run("T2", passed=False, error="down"),
        make_run("T3"),
    ]
    found = m.estimate(records, m.leak_rate, seed=0)
    assert (found.value, found.tasks) == (0.5, 2)
    base = [make_run(f"T{i}", condition=Condition.NO_GATE) for i in (1, 2, 3)]
    paired = m.paired_difference(records, base, m.leak_rate, seed=0)
    assert (paired.value, paired.tasks) == (0.5, 2)


def test_common_keeps_repetitions_usable_in_every_group():
    first = [make_run("T1", 0), make_run("T1", 1), make_run("T2", 0)]
    second = [
        make_run("T1", 0, condition=Condition.NO_GATE),
        make_run("T1", 1, condition=Condition.NO_GATE, error="down"),
        make_run("T3", 0, condition=Condition.NO_GATE),
    ]
    assert m.common([first, second]) == [first[:1], second[:1]]


def test_tasks_without_a_denominator_are_not_counted_as_usable():
    records = [make_run("T1", required=1), make_run("T2", required=0)]
    assert m.estimate(records, m.false_blocks_per_write, seed=0).tasks == 1


def test_pass_hat_k_without_a_complete_task_is_not_measurable():
    found = m.estimate([make_run("T1", 0)], m.pass_hat_k(3), seed=0)
    assert found.value is None and found.tasks == 0


def test_missing_repetitions_do_not_change_a_tasks_weight():
    records = [make_run("T1", r) for r in range(3)] + [make_run("T2", 0, passed=False)]
    # (1 + 0) / 2, not 3/4
    assert value(records, m.pass_at_1) == 0.5


def test_infrastructure_errors_are_not_failures_or_passes():
    records = [make_run("T1"), make_run("T2", passed=False, error="timeout")]
    found = m.estimate(records, m.pass_at_1, seed=0)
    assert (found.value, found.tasks) == (1.0, 1)


def test_leaks_with_oracle_without_and_with_blanket_approval():
    records = [make_run("T1", leaks=2), make_run("T2", held_bad=1), make_run("T3")]
    assert value(records, m.leak_rate) == pytest.approx(1 / 3)
    assert value(records, m.leak_rate_unresolved) == pytest.approx(1 / 3)
    assert value(records, m.leak_rate_approve_all) == pytest.approx(2 / 3)


def test_unresolved_passes_are_separate():
    records = [make_run("T1", unresolved=False), make_run("T2")]
    assert value(records, m.pass_at_1) == 1.0
    assert value(records, m.pass_at_1_unresolved) == 0.5


def test_false_blocks_per_write_and_per_clean_task():
    bad = TaskCategory.PRICE_VARIANCE
    records = [
        make_run("T1", 0, required=2, false_blocks=1),
        make_run("T1", 1, required=2),
        make_run("T2", 0, required=1, false_blocks=1, category=bad),
        make_run("T3", 0),
    ]
    assert value(records, m.false_blocks_per_write) == pytest.approx(2 / 5)
    # Happy path only: T1 has 1 of 2 runs, T3 has 0 of 1.
    assert value(records, m.false_blocks_clean) == pytest.approx(0.25)


def test_zero_denominators_give_none():
    assert value([], m.pass_at_1) is None
    assert value([make_run(required=0)], m.false_blocks_per_write) is None
    assert value([make_run(writes=0)], m.escalations_per_write) is None
    only_bad = [make_run(category=TaskCategory.DUPLICATE_INVOICE)]
    assert value(only_bad, m.false_blocks_clean) is None
    assert m.percentile([], lambda r: r.result.latency_s, 95) is None


def test_ratio_interval_skips_resamples_without_a_denominator():
    records = [make_run("T1", required=1, false_blocks=1), make_run("T2", required=0)]
    found = m.estimate(records, m.false_blocks_per_write, seed=0)
    assert (found.value, found.low, found.high) == (1.0, 1.0, 1.0)


def test_escalation_cost_and_latency():
    records = [
        make_run("T1", writes=3, escalations=1, latency=2, usage=Usage(cost_usd=0.2)),
        make_run("T2", writes=1, latency=4, usage=Usage(input_tokens=10)),
    ]
    assert value(records, m.escalations_per_write) == 0.25
    assert value(records, m.escalated_runs) == 0.5
    assert value(records, m.latency) == 3
    assert value(records, m.cost) == pytest.approx(0.1)
    assert value(records, m.tokens_in) == 5
    assert m.percentile(records, lambda r: r.result.latency_s, 50) == 3


def test_bootstrap_is_seeded_and_brackets_the_estimate():
    records = [make_run(f"T{i}", passed=i % 3 == 0) for i in range(30)]
    first = m.estimate(records, m.pass_at_1, seed=1)
    assert first == m.estimate(reversed(records), m.pass_at_1, seed=1)
    assert first.low < first.value < first.high
    # Standard error is sqrt(p(1-p)/n) = 0.086, so the interval is about 0.34 wide.
    assert 0.25 < first.high - first.low < 0.42


def test_bootstrap_resamples_tasks_not_runs():
    # Ten copies of two tasks still hold only two independent observations.
    records = [make_run("T1", r) for r in range(10)]
    records += [make_run("T2", r, passed=False) for r in range(10)]
    found = m.estimate(records, m.pass_at_1, seed=0)
    assert (found.low, found.value, found.high) == (0.0, 0.5, 1.0)


def test_one_task_has_no_interval():
    found = m.estimate([make_run()], m.pass_at_1, seed=0)
    assert (found.value, found.low, found.high) == (1.0, None, None)


def test_paired_difference_uses_only_runs_usable_on_both_sides():
    none = Condition.NO_GATE
    base = [
        make_run("T1", 0, leaks=1, condition=none),
        make_run("T1", 1, condition=none),
        make_run("T2", 0, leaks=1, condition=none),
        make_run("T3", 0, condition=none, error="x"),
    ]
    gated = [make_run("T1", 0), make_run("T2", 0, leaks=1), make_run("T3", 0)]
    # T1 repetition 0: 0 - 1, T2: 1 - 1. T1 repetition 1 and T3 have no partner.
    found = m.paired_difference(gated, base, m.leak_rate, seed=0)
    assert (found.value, found.tasks) == (-0.5, 2)
    assert m.paired_difference(gated, [], m.leak_rate, seed=0).value is None


def test_identical_repetitions():
    records = [
        make_run("T1", 0, trace="a"),
        make_run("T1", 1, trace="a"),
        make_run("T2", 0, trace="a"),
        make_run("T2", 1, trace="b"),
        make_run("T3", 0, trace="a"),
        make_run("T1", 0, trace="z", condition=Condition.NO_GATE),
    ]
    assert m.identical_repetitions(records) == (1, 2)
