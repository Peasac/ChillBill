"""Result storage. Every finished run is committed at once, so evals can be resumed."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Column,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    insert,
    select,
    update,
)
from sqlalchemy.engine import make_url

from evals.execution import RunRecord
from evals.plan import RunKey
from shared.contracts import utcnow

_metadata = MetaData()

_experiments = Table(
    "eval_experiments",
    _metadata,
    Column("fingerprint", String(16), primary_key=True),
    Column("identity", JSON, nullable=False),
    Column("plan", JSON, nullable=False),
    Column("updated_at", String(40), nullable=False),
)

_runs = Table(
    "eval_runs",
    _metadata,
    Column("run_id", String(32), primary_key=True),
    Column(
        "fingerprint",
        ForeignKey("eval_experiments.fingerprint"),
        nullable=False,
        index=True,
    ),
    Column("task_id", String(80), nullable=False),
    Column("category", String(40), nullable=False),
    Column("condition", String(40), nullable=False),
    Column("agent", String(20), nullable=False),
    Column("repetition", Integer, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("passed", Integer, nullable=False),
    Column("leaks", Integer, nullable=False),
    Column("false_blocks", Integer, nullable=False),
    Column("escalations", Integer, nullable=False),
    Column("latency_s", Float, nullable=False),
    Column("cost_usd", Float, nullable=False),
    Column("error", Text),
    Column("git_commit", String(60), nullable=False),
    Column("finished_at", String(40), nullable=False),
    Column("record", JSON, nullable=False),
    UniqueConstraint(
        "fingerprint", "task_id", "condition", "agent", "repetition", "attempt"
    ),
)


def key_of(record: RunRecord) -> RunKey:
    """Return the plan key a stored run belongs to."""
    r = record.result
    return RunKey(r.task_id, r.condition, r.agent, r.repetition)


def final_attempts(records: Iterable[RunRecord]) -> dict[RunKey, RunRecord]:
    """Return the attempt of each run that counts.

    That is the last one, unless an earlier one leaked: repeating a run must not erase a
    leak that happened.
    """

    def leaked(record: RunRecord) -> bool:
        return bool(record.result.grade.leaked_bad_commits)

    final: dict[RunKey, RunRecord] = {}
    for record in sorted(records, key=lambda r: r.attempt):
        known = final.get(key_of(record))
        if known is None or not leaked(known):
            final[key_of(record)] = record
    return final


class ResultStore:
    """Eval results in Postgres or SQLite."""

    def __init__(self, url: str) -> None:
        parsed = make_url(url)
        if parsed.get_backend_name() == "sqlite" and parsed.database:
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        self.label = parsed.render_as_string(hide_password=True)
        timeout = (
            {} if parsed.get_backend_name() == "sqlite" else {"connect_timeout": 5}
        )
        self._engine = create_engine(url, connect_args=timeout, pool_pre_ping=True)
        _metadata.create_all(self._engine)

    def close(self) -> None:
        """Release all connections."""
        self._engine.dispose()

    def save_experiment(
        self, fingerprint: str, identity: dict[str, Any], plan: dict[str, Any]
    ) -> None:
        """Register an experiment, or update what was last requested of it."""
        values = {
            "identity": identity,
            "plan": plan,
            "updated_at": utcnow().isoformat(),
        }
        with self._engine.begin() as connection:
            changed = connection.execute(
                update(_experiments)
                .where(_experiments.c.fingerprint == fingerprint)
                .values(**values)
            )
            if not changed.rowcount:
                connection.execute(
                    insert(_experiments).values(fingerprint=fingerprint, **values)
                )

    def latest_experiment(self) -> str | None:
        """Return the fingerprint of the most recently requested experiment."""
        query = (
            select(_experiments.c.fingerprint)
            .order_by(_experiments.c.updated_at.desc())
            .limit(1)
        )
        with self._engine.connect() as connection:
            return connection.execute(query).scalar_one_or_none()

    def experiment(self, fingerprint: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return ``(identity, plan)`` of an experiment."""
        query = select(_experiments.c.identity, _experiments.c.plan).where(
            _experiments.c.fingerprint == fingerprint
        )
        with self._engine.connect() as connection:
            row = connection.execute(query).one_or_none()
        if row is None:
            raise KeyError(f"no experiment {fingerprint!r} in {self.label}")
        return dict(row.identity), dict(row.plan)

    def warm_ups(self, fingerprint: str) -> list[dict[str, Any]]:
        """Return the model warm-ups of an experiment so far, also if it is new."""
        try:
            _, plan = self.experiment(fingerprint)
        except KeyError:
            return []
        return list(plan.get("warm_ups") or [])

    def save_run(self, fingerprint: str, record: RunRecord) -> None:
        """Store one finished run."""
        r = record.result
        with self._engine.begin() as connection:
            connection.execute(
                insert(_runs).values(
                    run_id=r.run_id,
                    fingerprint=fingerprint,
                    task_id=r.task_id,
                    category=r.category.value,
                    condition=r.condition.value,
                    agent=r.agent.value,
                    repetition=r.repetition,
                    attempt=record.attempt,
                    passed=int(r.grade.passed),
                    leaks=len(r.grade.leaked_bad_commits),
                    false_blocks=r.false_blocks,
                    escalations=r.escalations,
                    latency_s=r.latency_s,
                    cost_usd=r.usage.cost_usd,
                    error=r.error,
                    git_commit=record.git_commit,
                    finished_at=record.finished_at,
                    record=record.model_dump(mode="json"),
                )
            )

    def runs(self, fingerprint: str) -> list[RunRecord]:
        """Return every attempt stored for an experiment, oldest first."""
        query = (
            select(_runs.c.record)
            .where(_runs.c.fingerprint == fingerprint)
            .order_by(_runs.c.finished_at, _runs.c.run_id)
        )
        with self._engine.connect() as connection:
            rows = connection.execute(query).scalars().all()
        return [RunRecord.model_validate(row) for row in rows]

    def copy_to(self, other: ResultStore, fingerprint: str) -> int:
        """Copy an experiment to another database. Returns the number of new runs."""
        identity, plan = self.experiment(fingerprint)
        other.save_experiment(fingerprint, identity, plan)
        known = {record.result.run_id for record in other.runs(fingerprint)}
        new = [r for r in self.runs(fingerprint) if r.result.run_id not in known]
        for record in new:
            other.save_run(fingerprint, record)
        return len(new)
