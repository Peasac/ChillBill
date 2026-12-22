"""Eval configuration, and the identity that decides which runs may be combined.

Everything that can change a run's outcome goes into the experiment identity: seed,
temperatures, exact models, code version and gate settings. Runs are stored under its
hash, so results from different setups can never end up in one table. ``MAX_TASKS``,
``K``, conditions and agent kinds only select which runs to do and are left out, which
lets a larger eval reuse the runs of a smaller one.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from shared.contracts import AgentKind, Condition, ModelInfo

ROOT = Path(__file__).resolve().parent.parent
RUNS_DIR = ROOT / "evals" / "runs"

GATED = (
    Condition.RULES_ONLY,
    Condition.LLM_JUDGE_TRUNCATED,
    Condition.CHILLBILL_FULL,
)

# Code that affects a run's outcome. Reporting code is left out on purpose: changing a
# chart must not discard hours of runs.
_CODE_PATHS = (
    "shared",
    "erp_mock",
    "tasks",
    "agents",
    "gate",
    "evals/clients.py",
    "evals/execution.py",
    "evals/oracle.py",
    "evals/plan.py",
    "evals/services.py",
)
_CODE_SUFFIXES = {".py", ".yaml", ".yml", ".json", ".txt", ".j2", ".sql"}

_IDENTITY_PREFIXES = (
    "AGENT_",
    "EVIDENCE_",
    "GATE_",
    "JUDGE_",
    "LLM_",
    "OLLAMA_NUM_",
    "POLICY_",
    "VERIFIER_",
)
_NEVER_STORE = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_URL", "_HOST")


class ConfigError(ValueError):
    """The eval configuration is invalid."""


def load_dotenv(path: Path, env: dict[str, str] | None = None) -> None:
    """Set variables from a ``.env`` file. Existing variables win."""
    target = os.environ if env is None else env
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip().removeprefix("export ")
        name, separator, value = line.partition("=")
        if separator and not line.startswith("#") and value.strip():
            target.setdefault(name.strip(), value.strip().strip("\"'"))


def _number[N: (int, float)](
    env: Mapping[str, str], name: str, default: N, minimum: float
) -> N:
    raw = env.get(name)
    try:
        value = type(default)(raw) if raw else default
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if not minimum <= value < float("inf"):
        raise ConfigError(f"{name} must be at least {minimum:g}, got {value}")
    return value


def _choices[E: StrEnum](
    env: Mapping[str, str], name: str, kind: type[E], default: Iterable[E]
) -> tuple[E, ...]:
    raw = [part.strip() for part in (env.get(name) or "").split(",") if part.strip()]
    try:
        chosen = {kind(part) for part in raw} if raw else set(default)
    except ValueError:
        allowed = ", ".join(kind)
        raise ConfigError(f"{name} accepts {allowed}; got {raw}") from None
    return tuple(item for item in kind if item in chosen)


@dataclass(frozen=True)
class EvalConfig:
    """Settings of one ``python -m evals.run`` invocation."""

    max_tasks: int = 30
    k: int = 3
    concurrency: int = 1
    seed: int = 0
    temperature: float = 0.3
    conditions: tuple[Condition, ...] = tuple(Condition)
    agents: tuple[AgentKind, ...] = (AgentKind.MULTI,)
    run_timeout_s: float = 1800.0
    start_timeout_s: float = 180.0
    max_consecutive_errors: int = 5
    retry_errors: bool = True
    bootstrap: int = 2000
    max_minutes: float = 0.0
    """Stop after the task repetition in which this time has passed. 0 is off."""
    database_url: str | None = None
    service_database_url: str | None = None
    erp_url: str | None = None
    gate_urls: tuple[tuple[Condition, str], ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> EvalConfig:
        """Read the configuration, rejecting invalid values."""
        gate_urls = tuple(
            (condition, url.rstrip("/"))
            for condition in GATED
            if (url := env.get(f"EVAL_GATE_URL_{condition.name}"))
        )
        erp_url = env.get("EVAL_ERP_URL")
        if gate_urls and not erp_url:
            raise ConfigError(
                "EVAL_GATE_URL_* needs EVAL_ERP_URL: the runner must reset the same "
                "ERP that the gate writes to"
            )
        return cls(
            max_tasks=_number(env, "MAX_TASKS", 30, 1),
            k=_number(env, "K", 3, 1),
            concurrency=_number(env, "EVAL_CONCURRENCY", 1, 1),
            seed=_number(env, "EVAL_SEED", 0, 0),
            temperature=_number(env, "EVAL_TEMPERATURE", 0.3, 0),
            conditions=_choices(env, "EVAL_CONDITIONS", Condition, Condition),
            agents=_choices(env, "EVAL_AGENTS", AgentKind, [AgentKind.MULTI]),
            run_timeout_s=_number(env, "EVAL_RUN_TIMEOUT_S", 1800.0, 1),
            start_timeout_s=_number(env, "EVAL_START_TIMEOUT_S", 180.0, 1),
            max_consecutive_errors=_number(env, "EVAL_MAX_CONSECUTIVE_ERRORS", 5, 1),
            retry_errors=(env.get("EVAL_RETRY_ERRORS") or "1") != "0",
            bootstrap=_number(env, "EVAL_BOOTSTRAP", 2000, 100),
            max_minutes=_number(env, "EVAL_MAX_MINUTES", 0.0, 0),
            database_url=env.get("EVAL_DATABASE_URL") or None,
            service_database_url=env.get("EVAL_SERVICE_DATABASE_URL") or None,
            erp_url=erp_url.rstrip("/") if erp_url else None,
            gate_urls=gate_urls,
        )

    @property
    def gated(self) -> tuple[Condition, ...]:
        """Selected conditions that run behind the gate."""
        return tuple(c for c in self.conditions if c in GATED)

    @property
    def results_url(self) -> str:
        """Database holding the results: a local SQLite file unless set explicitly."""
        return self.database_url or f"sqlite:///{(RUNS_DIR / 'evals.db').as_posix()}"


def code_version(root: Path = ROOT) -> str:
    """Hash the source files that affect a run, committed or not."""
    digest = hashlib.sha256()
    for entry in _CODE_PATHS:
        path = root / entry
        files = [path] if path.is_file() else sorted(path.rglob("*"))
        for file in files:
            if file.suffix in _CODE_SUFFIXES and "__pycache__" not in file.parts:
                digest.update(file.relative_to(root).as_posix().encode())
                # Line endings differ between checkouts of the same commit.
                digest.update(file.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:16]


def git_commit(root: Path = ROOT) -> str:
    """Return the current commit, marked ``-dirty`` if evaluated code is not in it."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout.strip()

    try:
        commit = git("rev-parse", "--short=12", "HEAD")
        # Includes untracked files. A path that does not exist is no error here.
        changed = git("status", "--porcelain", "--", *_CODE_PATHS)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{commit}-dirty" if changed else commit


@dataclass(frozen=True)
class Models:
    """Exact models under test. The digests pin the weights behind a mutable tag."""

    agent: ModelInfo
    verifier: ModelInfo | None = None
    judge: ModelInfo | None = None
    agent_digest: str | None = None
    verifier_digest: str | None = None
    judge_digest: str | None = None

    def of_gate(self, condition: Condition) -> ModelInfo | None:
        """Return the model that reviews writes in a condition, if any."""
        if condition is Condition.CHILLBILL_FULL:
            return self.verifier
        if condition is Condition.LLM_JUDGE_TRUNCATED:
            return self.judge
        return None


def _default_settings() -> dict[str, str]:
    """Return the values that apply when a variable is not set.

    Recording them makes the setup readable, and setting a variable to its default does
    not start a new experiment.
    """
    from gate.evidence import DEFAULT_MAX_CHARS
    from gate.verifier import DEFAULT_TRUNCATE_TOKENS

    return {
        "EVIDENCE_MAX_CHARS": str(DEFAULT_MAX_CHARS),
        "GATE_LLM_SEED": "0",
        "LLM_TRUNCATE_TOKENS": str(DEFAULT_TRUNCATE_TOKENS),
        # As in shared/llm.py. ``LLM_TEMPERATURE`` is what the gate's models use.
        "LLM_TEMPERATURE": "0",
        "LLM_THINK": "0",
        "LLM_TIMEOUT_S": "180",
        "OLLAMA_NUM_CTX": "16384",
    }


def _gate_policy() -> dict[str, Any]:
    """Return how the gate routes payments and LLM objections, in every condition."""
    text = (ROOT / "gate" / "policy.yaml").read_text(encoding="utf-8")
    policy = yaml.safe_load(text)
    return {name: policy.get(name) or {} for name in ("irreversible", "llm")}


def experiment_identity(
    config: EvalConfig, models: Models, env: Mapping[str, str], code: str
) -> dict[str, Any]:
    """Return everything that must match for two runs to be comparable."""
    settings = _default_settings() | {
        name: value
        for name, value in sorted(env.items())
        if name.startswith(_IDENTITY_PREFIXES)
        and not name.endswith(_NEVER_STORE)
        and value
        # Set per condition by the runner, or recorded separately below.
        and name not in {"GATE_MODE", "AGENT_MODEL", "VERIFIER_MODEL", "JUDGE_MODEL"}
    }

    def dump(info: ModelInfo | None) -> dict[str, Any] | None:
        return info.model_dump() if info else None

    return {
        "seed": config.seed,
        "agent_temperature": config.temperature,
        "agent_model": dump(models.agent),
        "agent_digest": models.agent_digest,
        "verifier_model": dump(models.verifier),
        "verifier_digest": models.verifier_digest,
        "judge_model": dump(models.judge),
        "judge_digest": models.judge_digest,
        "concurrency": config.concurrency,
        "run_timeout_s": config.run_timeout_s,
        "code_version": code,
        "external_services": sorted(
            (["erp_mock"] if config.erp_url else [])
            + [f"gate:{condition}" for condition, _ in config.gate_urls]
        ),
        "settings": dict(sorted(settings.items())),
        "gate_policy": _gate_policy(),
    }


def fingerprint(identity: Mapping[str, Any]) -> str:
    """Return the short hash that names an experiment."""
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]
