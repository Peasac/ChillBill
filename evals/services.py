"""Starts and stops the ERP and one gate per condition.

Services with a configured URL are used as they are and never stopped. Started services
get free ports and, by default, throwaway SQLite databases, so an eval cannot touch
development data.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import IO

import httpx

from evals.config import ROOT, RUNS_DIR, EvalConfig
from shared.contracts import Condition

ERP_APP = "erp_mock.app:app"
GATE_APP = "gate.app:app"


def _remove(
    folder: Path, *, tries: int = 40, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Delete a folder. Windows refuses while a stopped service still closes files."""
    for _ in range(tries):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        sleep(0.25)
    print(f"Could not delete the temporary folder {folder}", file=sys.stderr)


class ServiceError(RuntimeError):
    """A service did not start, or died."""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@dataclass
class _Service:
    name: str
    url: str
    process: subprocess.Popen[bytes]
    log_path: Path
    log: IO[bytes]

    def tail(self) -> str:
        text = self.log_path.read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-15:])

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=20)
        self.log.close()


@dataclass
class Services:
    """Context manager that provides the service URLs for an eval."""

    config: EvalConfig
    erp_url: str = ""
    gate_urls: dict[Condition, str] = field(default_factory=dict)
    _started: list[_Service] = field(default_factory=list)
    _data: Path | None = None

    def __enter__(self) -> Services:
        try:
            self._start()
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._stop()

    def check(self) -> None:
        """Raise if a service started here has exited."""
        for service in self._started:
            code = service.process.poll()
            if code is not None:
                raise ServiceError(
                    f"{service.name} exited with code {code}:\n{service.tail()}"
                )

    def _start(self) -> None:
        self._data = Path(tempfile.mkdtemp(prefix="chillbill-eval-"))
        self.erp_url = self.config.erp_url or self._spawn("erp_mock", ERP_APP, {})
        external = dict(self.config.gate_urls)
        for condition in self.config.gated:
            self.gate_urls[condition] = external.get(condition) or self._spawn(
                f"gate-{condition}",
                GATE_APP,
                {
                    "ERP_URL": self.erp_url,
                    "GATE_MODE": condition.value,
                    "ALLOW_MODE_OVERRIDE": "0",
                },
            )
        for service in self._started:
            self._wait_healthy(service)

    def _spawn(self, name: str, app: str, extra: dict[str, str]) -> str:
        assert self._data is not None
        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        database = self.config.service_database_url or (
            f"sqlite:///{(self._data / f'{name}.db').as_posix()}"
        )
        env = {**os.environ, "DATABASE_URL": database, "PORT": str(port), **extra}
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = RUNS_DIR / f"{name}.log"
        log = log_path.open("wb")
        command = [sys.executable, "-m", "uvicorn", app, "--host", "127.0.0.1"]
        try:
            process = subprocess.Popen(
                [*command, "--port", str(port), "--log-level", "warning"],
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                # Ctrl-C must reach only the runner, which then stops the services.
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                start_new_session=os.name == "posix",
            )
        except OSError:
            log.close()
            raise
        self._started.append(_Service(name, url, process, log_path, log))
        return url

    def _wait_healthy(
        self, service: _Service, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        deadline = time.monotonic() + self.config.start_timeout_s
        while time.monotonic() < deadline:
            self.check()
            with contextlib.suppress(httpx.TransportError):
                if httpx.get(f"{service.url}/health", timeout=5).is_success:
                    return
            sleep(0.5)
        raise ServiceError(
            f"{service.name} is not healthy after {self.config.start_timeout_s:.0f}s:\n"
            f"{service.tail()}"
        )

    def _stop(self) -> None:
        for service in reversed(self._started):
            service.stop()
        self._started.clear()
        if self._data is not None:
            _remove(self._data)
            self._data = None
