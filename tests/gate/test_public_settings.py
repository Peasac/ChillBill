"""Start-up checks, rate limits, client addresses and logs."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import gate.__main__ as gate_main
from gate.public import limits
from gate.public.limits import RateLimiter, client_key
from gate.public.logs import JsonFormatter
from gate.public.settings import Settings, SettingsError

SECRET = "x" * 40
SAFE = {
    "APP_ENV": "production",
    "GATE_SERVICE_TOKEN": SECRET,
    "LLM_DAILY_CALL_CAP": "500",
}


def test_nothing_is_enabled_by_default() -> None:
    env = {"LLM_PRICE_IN_PER_M": "0", "LLM_PRICE_OUT_PER_M": "0", "PORT": "8000"}
    assert Settings.from_env({}).enabled is False
    assert Settings.from_env(env).enabled is False


def test_production_starts_with_a_token_and_a_cap() -> None:
    settings = Settings.from_env(SAFE)
    assert settings.enabled and settings.json_logs
    priced = {
        "APP_ENV": "production",
        "GATE_SERVICE_TOKEN": SECRET,
        "LLM_DAILY_BUDGET_USD": "1.5",
        "LLM_PRICE_IN_PER_M": "0.1",
        "LLM_PRICE_OUT_PER_M": "0.4",
    }
    assert Settings.from_env(priced).call_cap is None


NO_CAP = {"LLM_DAILY_CALL_CAP": "", "LLM_DAILY_BUDGET_USD": "5"}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"GATE_SERVICE_TOKEN": ""}, "needs GATE_SERVICE_TOKEN"),
        ({"GATE_SERVICE_TOKEN": "short"}, "32 characters"),
        ({"GATE_AGENT_TOKEN": SECRET}, "must not hold"),
        ({"LLM_DAILY_CALL_CAP": ""}, "needs LLM_DAILY_CALL_CAP"),
        ({"LLM_DAILY_CALL_CAP": "nan"}, "LLM_DAILY_CALL_CAP must be"),
        ({"LLM_DAILY_CALL_CAP": "1.5"}, "whole number"),
        (NO_CAP, "above 0"),
        ({**NO_CAP, "LLM_PRICE_IN_PER_M": "1"}, "above 0"),
        # Also with a call cap: the budget would look active and never stop anything.
        ({"LLM_DAILY_CALL_CAP": "500", "LLM_DAILY_BUDGET_USD": "5"}, "above 0"),
        ({"LLM_DAILY_BUDGET_USD": "inf"}, "LLM_DAILY_BUDGET_USD must be"),
        ({"ALLOW_MODE_OVERRIDE": "1"}, "ALLOW_MODE_OVERRIDE"),
        ({"SANDBOX_MODE": "1"}, "AGENT_MODEL"),
        ({"APP_ENV": "prod"}, "APP_ENV must be"),
        ({"APP_ENV": "", "GATE_SERVICE_TOKEN": "", "SANDBOX_MODE": "1"}, "need GATE"),
    ],
)
def test_unsafe_settings_are_refused(changes: dict[str, str], message: str) -> None:
    with pytest.raises(SettingsError, match=message) as caught:
        Settings.from_env({**SAFE, **changes})
    assert SECRET not in str(caught.value)


def test_the_process_does_not_start_in_production_without_secrets() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GATE_", "LLM_"))}
    done = subprocess.run(
        [sys.executable, "-m", "gate"],
        env={**env, "APP_ENV": "production", "PORT": "1"},
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 1
    assert "GATE_SERVICE_TOKEN" in done.stderr


def test_without_new_variables_the_gate_starts_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("APP_ENV", "GATE_SERVICE_TOKEN", "SANDBOX_MODE", "LOG_FORMAT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("LLM_DAILY_CALL_CAP", raising=False)
    monkeypatch.delenv("LLM_DAILY_BUDGET_USD", raising=False)
    monkeypatch.delenv("GATE_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setenv("HOST", "127.0.0.1")
    started: list[object] = []
    monkeypatch.setattr(
        gate_main.uvicorn, "run", lambda *args, **kw: started.append((args, kw))
    )
    gate_main.main()
    # The keep-alive must outlast the time for which the UI reuses a connection.
    options = {
        "host": "127.0.0.1",
        "port": 8123,
        "workers": 1,
        "timeout_keep_alive": 75,
    }
    assert started == [(("gate.app:app",), options)]


def test_a_production_process_logs_json_only(tmp_path: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "gate"],
        env={
            **os.environ,
            **SAFE,
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "DATABASE_URL": f"sqlite:///{(tmp_path / 'g.db').as_posix()}",
        },
        cwd=Path(__file__).parents[2],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as http:
            for _ in range(300):
                try:
                    assert http.get("/health").json() == {"status": "ok"}
                    break
                except httpx.TransportError:
                    time.sleep(0.2)
            headers = {"X-Session-Id": "private-session"}
            assert http.get("/audit", headers=headers).status_code == 401
            headers["X-Service-Token"] = SECRET
            assert http.get("/audit", headers=headers).json() == []
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=30)
    entries = [json.loads(line) for line in output.splitlines()]
    requests = [e for e in entries if e["message"] == "request"]
    assert [(e["path"], e["status"]) for e in requests] == [
        ("/audit", 401),
        ("/audit", 200),
    ]
    assert "private-session" not in output and SECRET not in output


def test_rate_limiter_counts_per_key_and_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    limiter = RateLimiter(2, 60, clock=lambda: now[0])
    assert [limiter.allow("a") for _ in range(3)] == [True, True, False]
    assert limiter.allow("b")
    now[0] = 60
    assert limiter.allow("a")
    monkeypatch.setattr(limits, "MAX_KEYS", 10)
    for i in range(50):
        limiter.allow(f"key-{i}")
    assert len(limiter._hits) <= 11


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("::ffff:203.0.113.9", "203.0.113.9"),
        ("2001:db8:1:2:3::4", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff::9", "2001:db8:1:2::/64"),
        ("1.1.1.1, 2.2.2.2", "unknown"),
        ("nonsense", "unknown"),
        (None, "unknown"),
    ],
)
def test_client_key(address: str | None, key: str) -> None:
    assert client_key(address) == key


def test_logs_are_json_without_secrets_or_exception_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "very-secret-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:hunter2hunter2@db/x")
    formatter = JsonFormatter()
    try:
        raise ValueError("the full prompt of the model")
    except ValueError:
        info = sys.exc_info()
    text = "failed with very-secret-key and hunter2hunter2 " + "y" * 900
    record = logging.LogRecord("gate", logging.ERROR, "f", 1, text, (), info)
    record.fields = {"path": "/mcp"}
    line = formatter.format(record)
    entry = json.loads(line)
    assert "\n" not in line
    assert entry["path"] == "/mcp" and entry["error"] == "ValueError"
    assert len(entry["message"]) == 500
    for hidden in ("very-secret-key", "hunter2hunter2", "full prompt"):
        assert hidden not in line
