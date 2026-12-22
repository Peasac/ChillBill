"""The mock ERP, but the process dies while answering a write.

``python -m tests.e2e.dying_erp`` carries out the first request whose path ends with
``DIE_ON`` and exits before replying, as a crash right after the commit would.
"""

from __future__ import annotations

import os

import uvicorn
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from erp_mock.app import app


def dying(inner: ASGIApp, suffix: str) -> ASGIApp:
    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].endswith(suffix):
            await inner(scope, receive, send)
            return

        async def die(message: Message) -> None:
            os._exit(1)

        await inner(scope, receive, die)

    return wrapped


if __name__ == "__main__":
    uvicorn.run(
        dying(app, os.environ["DIE_ON"]),
        host=os.environ["HOST"],
        port=int(os.environ["PORT"]),
    )
