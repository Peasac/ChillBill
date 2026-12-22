"""Writes ``results.md`` and its charts from stored runs, and nothing else."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evals import metrics as m
from evals.execution import RunRecord
from evals.metrics import Estimate, Metric
from evals.plan import RunKey
from evals.plots import Panel, heatmaps, interval_chart
from evals.sanity import Check, sanity_checks
from evals.store import final_attempts, key_of
from shared.contracts import AgentKind, Condition, TaskCategory

MIN_TASKS_FOR_INTERVAL = 5


@dataclass
class Report:
    """The runs an experiment requested, and what is known about them."""

    fingerprint: str
    identity: dict[str, Any]
    plan: dict[str, Any]
    records: list[RunRecord]
    all_attempts: list[RunRecord]
    planned: list[RunKey] = field(default_factory=list)

    @classmethod
    def build(
        cls,
        fingerprint: str,
        identity: dict[str, Any],
        plan: dict[str, Any],
        attempts: Sequence[RunRecord],
    ) -> Report:
        """Select the requested runs, leaving out stored runs of a larger request."""
        planned = [
            RunKey(task_id, Condition(condition), AgentKind(agent), repetition)
            for repetition in range(plan["k"])
            for task_id in plan["tasks"]
            for agent in plan["agents"]
            for condition in plan["conditions"]
        ]
        wanted = set(planned)
        attempts = [r for r in attempts if key_of(r) in wanted]
        final = final_attempts(attempts)
        records = [final[key] for key in planned if key in final]
        return cls(fingerprint, identity, plan, records, attempts, planned)

    @property
    def k(self) -> int:
        """Requested repetitions."""
        return int(self.plan["k"])

    @property
    def conditions(self) -> list[Condition]:
        """Requested conditions."""
        return [Condition(c) for c in self.plan["conditions"]]

    @property
    def agents(self) -> list[AgentKind]:
        """Requested agent kinds."""
        return [AgentKind(a) for a in self.plan["agents"]]

    @property
    def hat_k_note(self) -> str | None:
        """Why pass^k cannot be reported, if it cannot."""
        if self.k == 1:
            return "n/a (k=1)"
        if self.identity["agent_temperature"] == 0:
            return "n/a (temperature 0)"
        return None

    def select(self, agent: AgentKind, condition: Condition) -> list[RunRecord]:
        """Return the final attempts of one agent and condition."""
        return [
            r
            for r in self.records
            if r.result.agent is agent and r.result.condition is condition
        ]

    def estimate(self, records: Sequence[RunRecord], metric: Metric) -> Estimate:
        """Estimate a metric with the experiment's bootstrap settings."""
        return m.estimate(
            records,
            metric,
            seed=int(self.identity["seed"]),
            samples=int(self.plan["bootstrap"]),
        )


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def _percent(e: Estimate, min_tasks: int = 0) -> str:
    if e.value is None:
        return "n/a"
    text = f"{e.value:.1%}"
    if e.low is None or e.high is None:
        return f"{text} (one task)"
    if e.tasks < min_tasks:
        return text
    if e.low == e.high:
        return f"{text} †"
    return f"{text} [{100 * e.low:.1f}, {100 * e.high:.1f}]"


def _points(e: Estimate) -> str:
    if e.value is None:
        return "n/a"
    text = f"{100 * e.value:+.1f} pp"
    if e.low is None or e.high is None:
        return f"{text} (one task)"
    return f"{text} [{100 * e.low:+.1f}, {100 * e.high:+.1f}]"


def _amount(e: Estimate, digits: int = 0, unit: str = "") -> str:
    if e.value is None:
        return "n/a"
    text = f"{e.value:,.{digits}f}{unit}"
    if e.low is None or e.high is None:
        return text
    return f"{text} [{e.low:,.{digits}f}, {e.high:,.{digits}f}]"


def _model(info: dict[str, Any] | None, digest: str | None) -> str:
    if info is None:
        return "none"
    text = f"{info['provider']} / `{info['model']}`, quantization "
    text += info["quantization"] or "not reported"
    return text + (f", digest `{digest[:12]}`" if digest else "")


def _setup(report: Report) -> str:
    identity = report.identity
    commits = sorted({r.git_commit for r in report.records})
    settings = ", ".join(f"`{k}={v}`" for k, v in identity["settings"].items())
    rows = [
        ["Experiment", f"`{report.fingerprint}`"],
        ["Agent model", _model(identity["agent_model"], identity["agent_digest"])],
        [
            "Verifier model (`chillbill_full`)",
            _model(identity["verifier_model"], identity["verifier_digest"]),
        ],
        [
            "Judge model (`llm_judge_truncated`)",
            _model(identity["judge_model"], identity["judge_digest"]),
        ],
        ["Tasks", f"{len(report.plan['tasks'])}, keeping the pool's category mix"],
        ["Repetitions (k)", str(report.k)],
        ["Conditions", ", ".join(report.conditions)],
        ["Agents", ", ".join(report.agents)],
        ["Seed", str(identity["seed"])],
        [
            "Temperature",
            f"agent {identity['agent_temperature']:g}, "
            f"verifier and judge {identity['settings'].get('LLM_TEMPERATURE', '0')}",
        ],
        ["Concurrency", str(identity["concurrency"])],
        ["Git commit", ", ".join(f"`{c}`" for c in commits)],
        ["Code version", f"`{identity['code_version']}`"],
        ["Other settings", settings],
        ["External services", ", ".join(identity["external_services"]) or "none"],
        ["Last run finished", max(r.finished_at for r in report.records)],
    ]
    return _table(["Setting", "Value"], rows)


def _coverage(report: Report) -> str:
    planned = Counter((key.agent, key.condition) for key in report.planned)
    failed = Counter(
        (r.result.agent, r.result.condition) for r in report.all_attempts
        if r.result.error is not None
    )  # fmt: skip
    rows = []
    for agent in report.agents:
        for condition in report.conditions:
            records = report.select(agent, condition)
            errors = [r for r in records if r.result.error is not None]
            leaked = sum(bool(r.result.grade.leaked_bad_commits) for r in errors)
            rows.append(
                [
                    agent.value,
                    condition.value,
                    str(planned[agent, condition]),
                    str(len(records) - len(errors)),
                    str(len(errors)),
                    str(planned[agent, condition] - len(records)),
                    str(failed[agent, condition] - len(errors)),
                    str(leaked),
                ]
            )
    return _table(
        [
            "Agent",
            "Condition",
            "Planned",
            "Usable",
            "Infrastructure errors",
            "Not run",
            "Errored attempts repeated since",
            "Errored runs with a leak",
        ],
        rows,
    )


def _main_table(report: Report, agent: AgentKind) -> str:
    rows = []
    for condition in report.conditions:
        records = report.select(agent, condition)
        good = [r for r in records if r.result.error is None]
        hat_k = report.hat_k_note
        if hat_k is None:
            found = report.estimate(records, m.pass_hat_k(report.k))
            hat_k = f"{_percent(found)}, {found.tasks} tasks"
        rows.append(
            [
                condition.value,
                _percent(report.estimate(records, m.leak_rate)),
                str(sum(len(r.result.grade.leaked_bad_commits) for r in good)),
                _percent(report.estimate(records, m.pass_at_1)),
                hat_k,
                _percent(report.estimate(records, m.false_blocks_per_write)),
                _percent(report.estimate(records, m.false_blocks_clean)),
                _percent(report.estimate(records, m.escalations_per_write)),
                _percent(report.estimate(records, m.escalated_runs)),
            ]
        )
    return _table(
        [
            "Condition",
            "Runs with a leak",
            "Leaked bad commits",
            "pass@1",
            f"pass^{report.k}",
            "False blocks per required write",
            "Happy-path runs with a false block",
            "Escalations per write",
            "Runs with an escalation",
        ],
        rows,
    )


def _escalation_table(report: Report, agent: AgentKind) -> str:
    rows = []
    for condition in report.conditions:
        records = report.select(agent, condition)
        hat_k = report.hat_k_note or _percent(
            report.estimate(records, m.pass_hat_k(report.k, unresolved=True))
        )
        rows.append(
            [
                condition.value,
                _percent(report.estimate(records, m.leak_rate_unresolved)),
                _percent(report.estimate(records, m.leak_rate_approve_all)),
                _percent(report.estimate(records, m.pass_at_1)),
                _percent(report.estimate(records, m.pass_at_1_unresolved)),
                hat_k,
            ]
        )
    return _table(
        [
            "Condition",
            "Leaks, all unresolved",
            "Leaks, all approved",
            "pass@1, oracle",
            "pass@1, all unresolved",
            f"pass^{report.k}, all unresolved",
        ],
        rows,
    )


def _paired_table(report: Report, agent: AgentKind) -> str | None:
    if Condition.NO_GATE not in report.conditions:
        return None
    base = report.select(agent, Condition.NO_GATE)
    seed, samples = int(report.identity["seed"]), int(report.plan["bootstrap"])
    rows = []
    for condition in report.conditions:
        if condition is Condition.NO_GATE:
            continue
        records = report.select(agent, condition)
        found = [
            m.paired_difference(records, base, metric, seed=seed, samples=samples)
            for metric in (m.leak_rate, m.pass_at_1, m.pass_at_1_unresolved)
        ]
        rows.append([condition.value, *map(_points, found), str(found[0].tasks)])
    if not rows:
        return None
    return _table(
        [
            "Condition",
            "Runs with a leak",
            "pass@1, oracle",
            "pass@1, all unresolved",
            "Tasks",
        ],
        rows,
    )


def _categories(records: Sequence[RunRecord]) -> list[TaskCategory]:
    present = {r.result.category for r in records}
    return [category for category in TaskCategory if category in present]


def _category_table(report: Report, agent: AgentKind, metric: Metric) -> str:
    rows = []
    for category in _categories(report.records):
        cells, tasks = [], 0
        for condition in report.conditions:
            chosen = [
                r
                for r in report.select(agent, condition)
                if r.result.category is category
            ]
            found = report.estimate(chosen, metric)
            tasks = max(tasks, found.tasks)
            cells.append(_percent(found, MIN_TASKS_FOR_INTERVAL))
        rows.append([category.value, str(tasks), *cells])
    return _table(["Category", "Tasks", *report.conditions], rows)


def _cost_table(report: Report, agent: AgentKind) -> str:
    rows = []
    for condition in report.conditions:
        records = report.select(agent, condition)
        p95 = m.percentile(records, lambda r: r.result.latency_s, 95)
        rows.append(
            [
                condition.value,
                _amount(report.estimate(records, m.cost), 5),
                _amount(report.estimate(records, m.tokens_in)),
                _amount(report.estimate(records, m.tokens_out)),
                _amount(report.estimate(records, m.latency), 1),
                "n/a" if p95 is None else f"{p95:.1f}",
            ]
        )
    return _table(
        [
            "Condition",
            "Cost per task (USD)",
            "Input tokens",
            "Output tokens",
            "Mean latency (s)",
            "p95 latency (s)",
        ],
        rows,
    )


def _errors(report: Report) -> str:
    counts: Counter[tuple[str, str]] = Counter()
    for record in report.all_attempts:
        if record.result.error is not None:
            message = " ".join(record.result.error.split())[:200].replace("|", "\\|")
            counts[record.result.condition.value, message] += 1
    if not counts:
        return "None, in any attempt."
    rows = [[c, str(n), message] for (c, message), n in counts.most_common(30)]
    text = _table(["Condition", "Attempts", "Error"], rows)
    if len(counts) > 30:
        text += f"\n\n{len(counts) - 30} more kinds of error are in the database."
    return text


def _caveats(report: Report) -> str:
    identity = report.identity
    n = len(report.plan["tasks"])
    bound = 1 - 0.05 ** (1 / n)
    items = [
        "Escalated writes are resolved by an **oracle approver** that reads the gold "
        "state: it approves exactly the writes the gold state requires and rejects the "
        "rest. A real reviewer does worse, so the oracle numbers are an upper bound. "
        "The escalation table shows the same runs with no reviewer and with one who "
        "approves everything.",
        "Approvals are resolved after the agent has finished and the agent is not "
        "resumed. A write that depends on a held one counts only if the agent "
        "proposed it anyway and the gate still accepts it after the first approval.",
        "Intervals are 95% percentile bootstrap intervals over tasks "
        f"({report.plan['bootstrap']} resamples, seeded). They cover task sampling, "
        "not a different model, prompt or seed.",
        "Category tables show no interval below "
        f"{MIN_TASKS_FOR_INTERVAL} tasks, where the bootstrap is not reliable.",
        f"† All tasks agree, so the bootstrap gives no interval. A rate of 0% over {n} "
        f"tasks is still compatible with a true rate of up to about {bound:.0%}; "
        "categories have fewer tasks and wider bounds.",
        "Runs with infrastructure errors are left out of all rates. pass^k uses only "
        "tasks with all repetitions usable.",
        "A false block is a BLOCK verdict on a write that the gold state still "
        "requires at that moment. Escalating such a write is not a false block, but it "
        "costs a human's time.",
        "Latency is the agent's wall-clock time including the gate, without the "
        "human's response time. It depends on this machine and its load.",
        "Tasks are synthetic and come from one generator.",
    ]
    if report.k > 1:
        if identity["agent_temperature"] == 0:
            items.insert(
                4,
                "The agent ran at temperature 0, where repetitions are copies of each "
                "other, so pass^k would only restate pass@1 and is not reported. Set "
                "`EVAL_TEMPERATURE` above 0 to measure it.",
            )
        else:
            same, total = m.identical_repetitions(report.records)
            items.insert(
                4,
                f"Repetitions differ by LLM seed at temperature "
                f"{identity['agent_temperature']:g}; the seed of a repetition is the "
                f"same in every condition. In {same} of {total} task and "
                "condition pairs all repetitions made identical tool calls.",
            )
    gated = [r for r in report.records if r.result.verifier_model is not None]
    if any(not r.verifier_usage_known for r in gated):
        items.append(
            "The gate did not report the token usage of every LLM review, so "
            "tokens and cost of the LLM conditions are **too low**. Latency does "
            "include the verifier."
        )
    if identity["agent_model"]["provider"] == "ollama":
        items.append(
            "Local models cost nothing per token unless `LLM_PRICE_*` is set, so "
            "compare tokens instead of cost. The numbers do not carry over to "
            "hosted models."
        )
    if identity["agent_model"]["provider"] == "fake":
        items.insert(
            0, "**These runs used a scripted fake model. They measure nothing.**"
        )
    if identity["external_services"]:
        items.append(
            "Some services were started outside the runner. Their code version and "
            "gate mode were not verified."
        )
    return "\n".join(f"- {item}" for item in items)


def _charts(report: Report, agent: AgentKind, folder: Path) -> list[tuple[str, Path]]:
    names = [c.value for c in report.conditions]
    chosen = {c.value: report.select(agent, c) for c in report.conditions}

    def panel(title: str, metric: Metric, percent: bool = True) -> Panel:
        found = {name: report.estimate(chosen[name], metric) for name in names}
        return Panel(title, found, percent)

    panels = [
        panel("Runs with a leak", m.leak_rate),
        panel("Happy-path runs falsely blocked", m.false_blocks_clean),
        panel("pass@1", m.pass_at_1),
    ]
    if report.hat_k_note is None:
        panels.append(panel(f"pass^{report.k}", m.pass_hat_k(report.k)))
    model = report.identity["agent_model"]["model"]
    subtitle = (
        f"{agent} agent on {model}, {len(report.plan['tasks'])} tasks, k={report.k}. "
        "Escalations resolved by the oracle."
    )
    rates = folder / f"rates_{agent}.png"
    interval_chart(
        rates, panels, names, title="Outcomes by condition, with 95% intervals",
        subtitle=subtitle,
    )  # fmt: skip

    grids = []
    rows = _categories(report.records)
    for title, metric in (
        ("Runs with a leak", m.leak_rate),
        ("pass@1", m.pass_at_1),
    ):
        values: dict[tuple[str, str], float | None] = {}
        for name, records in chosen.items():
            for category in rows:
                part = [r for r in records if r.result.category is category]
                values[category.value, name] = report.estimate(part, metric).value
        grids.append((title, values))
    heat = folder / f"categories_{agent}.png"
    heatmaps(
        heat, grids, [r.value for r in rows], names,
        title="Leaks and passes by task category", subtitle=subtitle,
    )  # fmt: skip

    effort = folder / f"effort_{agent}.png"
    interval_chart(
        effort,
        [
            panel("Latency per run (s)", m.latency, percent=False),
            panel("Input tokens per run", m.tokens_in, percent=False),
            panel("Output tokens per run", m.tokens_out, percent=False),
        ],
        names,
        title="Time and tokens by condition, mean with 95% intervals",
        subtitle=subtitle,
    )
    return [
        ("Outcomes by condition", rates),
        ("Leaks and passes by category", heat),
        ("Time and tokens by condition", effort),
    ]


def write_report(report: Report, path: Path) -> list[Check]:
    """Write ``path`` and a ``plots`` folder beside it. Returns the sanity checks."""
    if not report.records:
        raise ValueError("no stored runs to report")
    checks = sanity_checks(report)
    flagged = [check for check in checks if check.status == "FLAG"]
    parts = [
        "# Evaluation results",
        "Generated by `python -m evals.run` from stored runs. Do not edit by hand.",
    ]
    if flagged:
        names = ", ".join(check.name for check in flagged)
        parts.append(
            f"> **{len(flagged)} sanity checks need attention:** {names}. "
            "Read the sanity section before using these numbers."
        )
    parts += ["## Setup", _setup(report), "## Coverage", _coverage(report)]
    for agent in report.agents:
        parts += [
            f"## Results: `{agent}` agent",
            "Held writes are resolved by the oracle approver. Values are shown with "
            "95% bootstrap intervals over tasks.",
            _main_table(report, agent),
            "### Without the oracle",
            "The same runs if nobody resolves escalations, and if a careless human "
            "approves every one of them.",
            _escalation_table(report, agent),
        ]
        paired = _paired_table(report, agent)
        if paired is not None:
            parts += [
                "### Difference to `no_gate`",
                "Paired by task and repetition, in percentage points.",
                paired,
            ]
        parts += [
            "### Runs with a leak, by category",
            _category_table(report, agent, m.leak_rate),
            "### pass@1, by category",
            _category_table(report, agent, m.pass_at_1),
            "### Cost and latency",
            _cost_table(report, agent),
        ]
        for title, image in _charts(report, agent, path.parent / "plots"):
            parts.append(f"![{title}]({image.relative_to(path.parent).as_posix()})")
    parts += [
        "## Sanity checks",
        _table(
            ["Check", "Status", "Detail"],
            [[c.name, c.status, c.detail] for c in checks],
        ),
        "## Infrastructure errors",
        _errors(report),
        "## Caveats",
        _caveats(report),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n\n".join(parts) + "\n", encoding="utf-8", newline="\n")
    return checks
