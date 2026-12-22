"""Run the gateway: ``python -m gate``. ``PORT`` overrides the default 8000."""

from __future__ import annotations

import os

import uvicorn


def main() -> None:
    """Serve ``gate.app:app``.

    One worker process only: the per-session execution lock lives in memory.
    """
    uvicorn.run(
        "gate.app:app",
        host=os.environ.get("HOST") or "0.0.0.0",
        port=int(os.environ.get("PORT") or 8000),
        workers=1,
    )


if __name__ == "__main__":
    main()
