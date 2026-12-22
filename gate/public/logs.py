"""Structured logs: one JSON object per line, without secrets or prompts."""

from __future__ import annotations

import json
import logging
import os
import sys
import traceback
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

MAX_MESSAGE = 500
_SECRETS = (
    "GATE_SERVICE_TOKEN",
    "GATE_AGENT_TOKEN",
    "GEMINI_API_KEY",
    "OLLAMA_API_KEY",
    "DATABASE_URL",
)


def _secret_values() -> list[str]:
    values = [os.environ.get(name) or "" for name in _SECRETS]
    try:
        password = urlsplit(os.environ.get("DATABASE_URL") or "").password or ""
    except ValueError:
        password = ""
    values += [password, unquote(password)]
    # Longest first, so that a value inside another one leaves no remainder.
    return sorted({v for v in values if len(v) >= 8}, key=len, reverse=True)


class JsonFormatter(logging.Formatter):
    """Writes ``fields`` passed through ``extra`` next to the message.

    An exception is reduced to its type and place. Its text can quote what a model or a
    vendor wrote, which does not belong in the logs.
    """

    def __init__(self) -> None:
        super().__init__()
        self._secrets = _secret_values()

    def format(self, record: logging.LogRecord) -> str:
        """Return one line of JSON."""
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": self._clean(record.getMessage())[:MAX_MESSAGE],
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            entry |= fields
        if record.exc_info and record.exc_info[0] is not None:
            frames = traceback.extract_tb(record.exc_info[2])[-5:]
            entry["error"] = record.exc_info[0].__name__
            entry["at"] = [
                f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in frames
            ]
        return json.dumps(entry, ensure_ascii=False, default=str)

    def _clean(self, message: str) -> str:
        for secret in self._secrets:
            message = message.replace(secret, "[secret]")
        return message


def configure() -> None:
    """Send every log record to stdout as JSON."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastmcp"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    # The access middleware logs each request without its session ID.
    logging.getLogger("uvicorn.access").disabled = True
    for name in ("httpx", "httpx2", "httpcore", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)
