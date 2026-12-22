"""Run the ERP with ``python -m erp_mock``.

``python -m erp_mock openapi`` rewrites the committed ``erp_mock/openapi.json`` instead.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import uvicorn

from erp_mock.app import app

OPENAPI_PATH = Path(__file__).with_name("openapi.json")


def openapi_text() -> str:
    """Return the OpenAPI document as it is stored on disk."""
    return json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    """Parse the command line and run the chosen command."""
    parser = argparse.ArgumentParser(prog="python -m erp_mock")
    parser.add_argument(
        "command", nargs="?", choices=("serve", "openapi"), default="serve"
    )
    if parser.parse_args().command == "openapi":
        OPENAPI_PATH.write_text(openapi_text(), encoding="utf-8", newline="\n")
        return
    uvicorn.run(
        app,
        host=os.environ.get("HOST") or "127.0.0.1",
        port=int(os.environ.get("PORT", "8001")),
        # Longer than clients reuse an idle connection. With uvicorn's 5 s a client can
        # pick one that is just being closed and lose the request.
        timeout_keep_alive=75,
    )


if __name__ == "__main__":
    main()
