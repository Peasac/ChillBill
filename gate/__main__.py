"""Run the gateway: ``python -m gate``. ``PORT`` overrides the default 8000."""

from __future__ import annotations

import os
from typing import Any

import uvicorn

from gate.public.settings import Settings, SettingsError


def main() -> None:
    """Serve ``gate.app:app``.

    One worker process only: the per-session execution lock lives in memory.
    With the variables of a public deployment, ``gate.public.app`` serves it instead.
    """
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        raise SystemExit(f"The gate does not start: {exc}.") from None
    if settings.json_logs:
        from gate.public.logs import configure

        configure()
    options: dict[str, Any] = {"log_config": None} if settings.json_logs else {}
    if settings.enabled:
        # No proxy_headers: the peer address must not come from X-Forwarded-For.
        options |= {"factory": True, "proxy_headers": False}
    uvicorn.run(
        "gate.public.app:create_public_app" if settings.enabled else "gate.app:app",
        host=os.environ.get("HOST") or "127.0.0.1",
        port=int(os.environ.get("PORT") or 8000),
        workers=1,
        # Longer than clients reuse an idle connection. With uvicorn's 5 s a client can
        # pick one that is just being closed and lose the request.
        timeout_keep_alive=75,
        **options,
    )


if __name__ == "__main__":
    main()
