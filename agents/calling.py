"""Bounded tool-calling loop with a structured-output fallback.

The loop starts with native tool calling. It switches to asking for one JSON action per
turn when the model has no tool support, writes its calls as text, returns nothing, or
stops before the caller considers the work finished.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field, create_model

from agents.runtime import AgentError, Run, StepLimitExceeded
from shared.llm import LLMError, Message, ToolRequest, ToolSpec

MAX_CALLS_PER_TURN = 8
MAX_HISTORY_CHARS = 30_000
"""About 10k tokens, which leaves room for tools and the reply in a 16k context."""

BAD_TURNS_BEFORE_FALLBACK = 2
MAX_BAD_TURNS = 4
MAX_IDENTICAL_TURNS = 3
REMOVED = "[older result removed; look it up again if needed]"


class Action(BaseModel):
    """One step in fallback mode."""

    action: Literal["call_tool", "finish"]
    tool: str = Field(default="", description="Tool to call, or empty to finish.")
    args: dict[str, Any] = Field(default_factory=dict)
    message: str = Field(default="", description="Final report when finishing.")


async def tool_loop(
    run: Run,
    *,
    system: str,
    user: str,
    max_turns: int,
    tools: Iterable[str] | None = None,
    may_finish: Callable[[], bool] = lambda: True,
    stop_when: Callable[[], bool] = lambda: False,
) -> str:
    """Let the model call tools until it answers in text, and return that text.

    A text answer while ``may_finish`` is false is questioned once through the
    fallback. ``stop_when`` ends the loop early, with an empty answer, once the work is
    done. Raises ``StepLimitExceeded`` when ``max_turns`` is not enough.
    """
    specs = run.tools.specs(tools)
    history = [
        Message(role="system", content=system),
        Message(role="user", content=user),
    ]
    native = run.native_tools
    bad_turns = 0
    previous = ""
    identical = 0
    for _ in range(max_turns):
        _fit(history)
        if native:
            try:
                reply = await run.chat(history, specs)
            except LLMError as exc:
                if "does not support tools" not in str(exc):
                    raise
                run.native_tools = native = False
                continue
            requests, text = reply.tool_requests, reply.content.strip()
            unusable = reply.truncated or not text or _is_written_call(text, specs)
            if not requests and (unusable or not may_finish()):
                native = False
                continue
        else:
            requests, text = await _ask_action(run, history, specs)
        if not requests:
            return text

        requests = [_clean(r, specs) for r in requests]
        turn = json.dumps([[r.name, r.args] for r in requests], sort_keys=True)
        identical = identical + 1 if turn == previous else 1
        previous = turn
        if identical > MAX_IDENTICAL_TURNS:
            raise AgentError(f"kept repeating the same call: {turn[:200]}")

        history.append(Message(role="assistant", content=text, tool_requests=requests))
        usable = False
        for position, request in enumerate(requests, 1):
            problem = _problem(request, specs)
            if position > MAX_CALLS_PER_TURN:
                content = (
                    f"NOT EXECUTED: only {MAX_CALLS_PER_TURN} calls are carried "
                    "out per turn. Send this one again if it is still needed."
                )
            elif problem is None:
                usable = True
                outcome = await run.tools.call(request.name, request.args)
                content = outcome.for_model()
                if outcome.refused:
                    content += (
                        "\nThis is final while the records stay as they are. Do not "
                        "retry it unless a later write changes what it depends on."
                    )
            else:
                content = f"ERROR: {problem}"
            history.append(
                Message(
                    role="tool",
                    content=content,
                    tool_call_id=request.id,
                    tool_name=request.name,
                )
            )
        if stop_when():
            return ""
        bad_turns = 0 if usable else bad_turns + 1
        if bad_turns >= MAX_BAD_TURNS:
            raise AgentError("the model never produced a usable tool call")
        if bad_turns >= BAD_TURNS_BEFORE_FALLBACK:
            native = False
    raise StepLimitExceeded(f"not finished after {max_turns} turns")


def _is_written_call(text: str, specs: Sequence[ToolSpec]) -> bool:
    """True if a text reply is really a tool call in the wrong format."""
    if "<tool_call>" in text or "<function=" in text:
        return True
    names = "|".join(re.escape(s.name) for s in specs)
    return re.search(rf'"(?:{names})"\s*[,}}]|\b(?:{names})\(', text) is not None


def _clean(request: ToolRequest, specs: Sequence[ToolSpec]) -> ToolRequest:
    """Drop optional arguments the model filled with null or an empty string."""
    spec = next((s for s in specs if s.name == request.name), None)
    if spec is None:
        return request
    required = spec.parameters.get("required") or []
    args = {
        k: v for k, v in request.args.items() if k in required or v not in (None, "")
    }
    return request.model_copy(update={"args": args})


def _problem(request: ToolRequest, specs: Sequence[ToolSpec]) -> str | None:
    """Explain why a call cannot be sent. The server validates argument types."""
    spec = next((s for s in specs if s.name == request.name), None)
    if spec is None:
        names = ", ".join(s.name for s in specs)
        return f"unknown tool {request.name!r}. Available: {names}"
    known = spec.parameters.get("properties") or {}
    if unknown := sorted(set(request.args) - set(known)):
        return f"unknown arguments {unknown}. Allowed: {sorted(known)}"
    required = spec.parameters.get("required") or []
    if missing := [name for name in required if request.args.get(name) in (None, "")]:
        return f"missing arguments {missing}"
    return None


def _fit(history: list[Message]) -> None:
    """Blank the oldest tool results until the history fits the context.

    The two newest messages always stay, so the model sees what it just asked for.
    """
    size = sum(
        len(m.content) + sum(len(str(r.args)) for r in m.tool_requests) for m in history
    )
    for i, message in enumerate(history[:-2]):
        if size <= MAX_HISTORY_CHARS:
            return
        if message.role == "tool" and len(message.content) > len(REMOVED):
            size -= len(message.content) - len(REMOVED)
            history[i] = message.model_copy(update={"content": REMOVED})


async def _ask_action(
    run: Run, history: Sequence[Message], specs: Sequence[ToolSpec]
) -> tuple[list[ToolRequest], str]:
    """Get the next step as JSON, for models without usable native tool calls."""
    names = [s.name for s in specs]
    model = create_model(
        "Action",
        __base__=Action,
        tool=(str, Field(default="", json_schema_extra={"enum": [*names, ""]})),
    )
    listing = "\n".join(
        f"- {s.name}: {s.description} Args: "
        + json.dumps(s.parameters.get("properties") or {}, separators=(",", ":"))
        + f" Required: {s.parameters.get('required') or []}"
        for s in specs
    )
    guide = (
        f"{history[0].content}\n\nTools:\n{listing}\n\n"
        "Reply with one JSON object. To use a tool: "
        '{"action":"call_tool","tool":"<name>","args":{...}}. '
        'When everything is done: {"action":"finish","message":"<short report>"}.'
    )
    messages = [Message(role="system", content=guide), *_as_text(history[1:])]
    step = await run.ask(messages, model)
    if step.action == "finish":
        return [], step.message.strip() or "Finished without a report."
    return [ToolRequest(id="call_0", name=step.tool, args=step.args)], ""


def _as_text(history: Sequence[Message]) -> list[Message]:
    """Rewrite native tool turns as plain ones, matching the fallback format."""
    out: list[Message] = []
    for message in history:
        if message.role == "tool":
            result = f"Result of {message.tool_name}: {message.content}"
            out.append(Message(role="user", content=result))
        elif message.tool_requests:
            steps = [
                json.dumps({"action": "call_tool", "tool": r.name, "args": r.args})
                for r in message.tool_requests
            ]
            out.append(Message(role="assistant", content="\n".join(steps)))
        else:
            out.append(message)
    return out
