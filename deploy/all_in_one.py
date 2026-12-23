"""Run the ERP, the gate and the UI in one container, for hosts with one free service.

Only the UI listens on the network, on ``PORT``. If one service stops, all stop, and the
host restarts the container. Each service gets only the secrets that it needs.
"""

from __future__ import annotations

import os
import secrets
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from types import FrameType

ERP_PORT = "8001"
GATE_PORT = "8000"
START_TIMEOUT_S = 600
"""A free host may give the container only a tenth of a CPU."""

_UI_ONLY = ("UI_PASSWORD",)
_GATE_ONLY = ("GEMINI_API_KEY", "GATE_AGENT_TOKEN")


def environments(
    env: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Return the variables of the ERP, the gate and the UI."""
    common = {k: v for k, v in env.items() if k not in _UI_ONLY + _GATE_ONLY}
    # Both users of this token live here, so a new one at every start is enough.
    token = env.get("GATE_SERVICE_TOKEN") or secrets.token_hex(32)
    erp = common | {"HOST": "127.0.0.1", "PORT": ERP_PORT}
    erp.pop("GATE_SERVICE_TOKEN", None)
    gate = common | {k: env[k] for k in _GATE_ONLY if k in env}
    gate |= {
        "HOST": "127.0.0.1",
        "PORT": GATE_PORT,
        "ERP_URL": f"http://127.0.0.1:{ERP_PORT}",
        "GATE_SERVICE_TOKEN": token,
    }
    ui = common | {k: env[k] for k in _UI_ONLY if k in env}
    ui.pop("DATABASE_URL", None)
    ui |= {
        "HOSTNAME": "0.0.0.0",
        "PORT": env.get("PORT") or "10000",
        "GATE_URL": f"http://127.0.0.1:{GATE_PORT}",
        "GATE_SERVICE_TOKEN": token,
    }
    return erp, gate, ui


def wait_until_healthy(port: str, processes: list[subprocess.Popen[bytes]]) -> None:
    """Return when the service answers.

    Raises:
        SystemExit: a service stopped, or this one took too long.
    """
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if any(process.poll() is not None for process in processes):
            raise SystemExit("A service stopped while starting.")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=10):
                return
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    raise SystemExit(f"The service on port {port} did not start in time.")


def main() -> None:
    """Start the services in order and stop them together."""
    erp_env, gate_env, ui_env = environments(os.environ)
    processes: list[subprocess.Popen[bytes]] = []

    def stop(signum: int, frame: FrameType | None) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for module, env, port in (
            ("erp_mock", erp_env, ERP_PORT),
            ("gate", gate_env, GATE_PORT),
        ):
            processes.append(subprocess.Popen([sys.executable, "-m", module], env=env))
            wait_until_healthy(port, processes)
        # Last, so that the host sends visitors only when everything works.
        node = ["node", "--max-old-space-size=128", "server.js"]
        processes.append(subprocess.Popen(node, cwd="ui", env=ui_env))
        while all(process.poll() is None for process in processes):
            time.sleep(1)
        raise SystemExit("A service stopped, so the container stops too.")
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    main()
