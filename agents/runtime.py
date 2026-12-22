"""What both agents run on: the MCP toolbox and the metered, non-blocking LLM."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self

from fastmcp import Client
from fastmcp.client.client import CallToolResult
from fastmcp.client.transports import StreamableHttpTransport
from mcp_types import TextContent
from pydantic import BaseModel, ValidationError

from shared.contracts import (
    READ_TOOLS,
    SESSION_HEADER,
    WRITE_TOOLS,
    GateResult,
    GateStatus,
    ModelInfo,
    ToolCall,
    Usage,
)
from shared.llm import (
    LLMClient,
    LLMResponse,
    Message,
    ToolSpec,
    add_usage,
    complete_json,
)

AGENT_HEADER = "X-Agent-Id"
"""Header naming the agent, as described in ``docs/interfaces.md``."""

MAX_LLM_CALLS = 40
"""Hard ceiling on model calls in one run, over all nodes and retries."""

MAX_RESULT_CHARS = 6000
"""Longest tool result shown to the model (about 2k tokens)."""

TOOL_TIMEOUT_S = 600.0
"""A gated write may wait for a slow local verifier, including its retries."""

_MISSING = r"(?:ERP returned 404: )?[\w ]+ (?:{ids}) not found"
"""The ERP's reply for an unknown record, directly or through the gate."""

_BAD_ARGUMENTS = re.compile(r"\d+ validation errors? for call\[")
_CRASHED = "Error calling tool"
"""How the server reports an unexpected exception, as opposed to a refusal."""

_MAYBE_APPLIED = "The write may have been applied"
"""How the gate reports a write whose result it could not learn from the ERP."""

_RECORD_IDS = frozenset({"invoice_id", "payment_id", "entry_id", "vendor_id"})
"""Every record the ERP returns for a write has at least one of these."""


class AgentError(RuntimeError):
    """The agent cannot finish the request."""


class ServiceError(RuntimeError):
    """The ERP or the gate failed, which is not the agent's doing."""


class StepLimitExceeded(AgentError):
    """The run used up its allowance of turns or model calls."""


def describe_error(exc: BaseException) -> str:
    """Return a one-line description, unwrapping exception groups."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"[:500]


@dataclass(frozen=True)
class Outcome:
    """What happened to one tool call.

    ``unknown`` marks a write that was sent but may or may not have been applied.
    """

    call: ToolCall
    payload: dict[str, Any] = field(default_factory=dict)
    gate: GateResult | None = None
    error: str | None = None
    unknown: bool = False

    @property
    def not_found(self) -> bool:
        """True only if the ERP said that the requested record does not exist."""
        ids = "|".join(re.escape(str(value)) for value in self.call.args.values())
        pattern = _MISSING.format(ids=ids)
        return self.error is not None and bool(re.fullmatch(pattern, self.error))

    @property
    def broken_lookup(self) -> bool:
        """True if a lookup failed, so nothing is known about the record."""
        return (
            self.call.tool in READ_TOOLS
            and self.error is not None
            and not self.not_found
            and not _BAD_ARGUMENTS.match(self.error)
        )

    @property
    def status(self) -> GateStatus:
        """Gate status, or EXECUTED/FAILED when there is no gate."""
        if self.gate is not None:
            return self.gate.status
        return GateStatus.FAILED if self.error else GateStatus.EXECUTED

    @property
    def refused(self) -> bool:
        """True if a control blocked the write or is holding it for a human."""
        return self.status in (GateStatus.BLOCKED, GateStatus.PENDING_APPROVAL)

    def for_model(self) -> str:
        """Render the outcome for the model's context."""
        if self.error is not None:
            return f"ERROR: {self.error[:1000]}"
        if self.gate is None:
            return _shorten(self.payload)
        view: dict[str, Any] = {"status": self.gate.status.value}
        if self.gate.verdict.reasons:
            view["reasons"] = self.gate.verdict.reasons
        if self.gate.approval_id:
            view["approval_id"] = self.gate.approval_id
        if self.gate.error:
            view["error"] = self.gate.error
        if self.gate.result is not None:
            view["result"] = self.gate.result
        return _shorten(view)

    def summary(self) -> str:
        """Render one report line for a write, with the arguments that were sent."""
        target, args = describe_call(self.call)
        detail = self.error or ""
        if self.gate is not None:
            detail = self.gate.error or ""
            if self.refused:
                detail = "; ".join(self.gate.verdict.reasons)
        status = "SENT, OUTCOME UNKNOWN" if self.unknown else self.status.value
        line = f"{target}: {status}"
        if detail:
            line += f" ({detail})"
        return f"{line} with {args}" if args else line


def describe_call(call: ToolCall, *, hide: Iterable[str] = ()) -> tuple[str, str]:
    """Return the tool with the record it is about, and its other arguments."""
    keys = ("invoice_id", "vendor_id", "entry_id", "reference")
    key = next((k for k in keys if k in call.args), None)
    skipped = {key, *hide}
    rest = [f"{k} {str(v)[:200]}" for k, v in call.args.items() if k not in skipped]
    target = f"{call.tool} {call.args[key]}" if key else call.tool
    return target, ", ".join(rest)


def _dump(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _shorten(payload: dict[str, Any]) -> str:
    """Compact JSON within ``MAX_RESULT_CHARS``, saying so when anything is cut."""
    text = _dump(payload)
    if len(text) <= MAX_RESULT_CHARS:
        return text
    rows = payload.get("invoices")
    if isinstance(rows, list):
        slim = [
            {k: v for k, v in row.items() if k not in ("lines", "notes")}
            for row in rows
        ]
        text = "Line items and notes omitted. " + _dump({"invoices": slim})
        if len(text) <= MAX_RESULT_CHARS:
            return text
        text = f"{len(rows)} invoices. {text}"
    return text[:MAX_RESULT_CHARS] + "... [cut off: use a narrower lookup]"


def _payload(result: CallToolResult) -> dict[str, Any]:
    """Return the record a tool produced, however the server encoded it."""
    data: Any = result.structured_content
    if data is None:
        text = _text(result)
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = {"text": text}
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return data if isinstance(data, dict) else {"value": data}


def _text(result: CallToolResult) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, TextContent))


class Toolbox:
    """MCP client for one session that records every call it sends."""

    def __init__(self, mcp_url: str, session_id: str, agent_id: str) -> None:
        self._session_id = session_id
        self._agent_id = agent_id
        headers = {SESSION_HEADER: session_id, AGENT_HEADER: agent_id}
        self._client = Client(
            StreamableHttpTransport(mcp_url, headers=headers),
            timeout=TOOL_TIMEOUT_S,
        )
        self._stack = AsyncExitStack()
        self._specs: dict[str, ToolSpec] = {}
        self._refused: dict[str, Outcome] = {}
        self.calls: list[ToolCall] = []
        self.outcomes: list[Outcome] = []

    async def __aenter__(self) -> Self:
        await self._stack.enter_async_context(self._client)
        try:
            listed = await self._client.list_tools()
        except BaseException:
            await self._stack.aclose()
            raise
        self._specs = {
            tool.name: ToolSpec(
                name=tool.name,
                description=(tool.description or "").strip(),
                parameters=tool.input_schema,
            )
            for tool in listed
        }
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        exc: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        await self._stack.__aexit__(kind, exc, trace)

    @property
    def gate_results(self) -> list[GateResult]:
        """Every gate decision received, in order."""
        return [o.gate for o in self.outcomes if o.gate is not None]

    @property
    def writes(self) -> list[Outcome]:
        """Outcomes of write calls, in order."""
        return [o for o in self.outcomes if o.call.tool in WRITE_TOOLS]

    def write_report(self) -> str:
        """One line per write, or an empty string."""
        return "\n".join(o.summary() for o in self.writes)

    def specs(self, names: Iterable[str] | None = None) -> list[ToolSpec]:
        """Return the server's tools, or only those named."""
        if names is None:
            return list(self._specs.values())
        wanted = set(names)
        if missing := wanted - set(self._specs):
            raise AgentError(f"server does not offer: {', '.join(sorted(missing))}")
        return [spec for name, spec in self._specs.items() if name in wanted]

    async def call(self, tool: str, args: dict[str, Any]) -> Outcome:
        """Send one call. Tool errors come back as outcomes; lost connections raise.

        A write identical to one already blocked or held is not sent again while the
        records are unchanged: the earlier outcome is returned. Once any write executes,
        the control may decide differently, so everything may be sent again.

        A write whose outcome cannot be known is recorded as such and raises, which ends
        the run: sending it again could apply it twice.
        """
        key = f"{tool}:{json.dumps(args, sort_keys=True, default=str)}"
        if key in self._refused:
            return self._refused[key]
        call = ToolCall(
            call_id=f"{self._session_id}-{len(self.calls) + 1}",
            session_id=self._session_id,
            agent_id=self._agent_id,
            tool=tool,
            args=args,
        )
        self.calls.append(call)
        is_write = tool in WRITE_TOOLS
        try:
            result = await self._client.call_tool(tool, args, raise_on_error=False)
            outcome = _outcome(call, result)
        except BaseException:
            # A dying connection may surface here as a cancellation.
            if is_write:
                lost = "the reply was lost or unreadable"
                self.outcomes.append(Outcome(call, error=lost, unknown=True))
            raise
        self.outcomes.append(outcome)
        if outcome.unknown:
            detail = outcome.gate.error if outcome.gate else outcome.error
            raise ServiceError(f"{tool} failed: {detail}")
        if outcome.refused:
            self._refused[key] = outcome
        elif is_write and outcome.status is GateStatus.EXECUTED:
            self._refused.clear()
        return outcome


def _outcome(call: ToolCall, result: CallToolResult) -> Outcome:
    """Interpret a reply. Raises ``ServiceError`` if a write's reply is unreadable."""
    is_write = call.tool in WRITE_TOOLS
    if result.is_error:
        error = _text(result) or "tool failed"
        crashed = is_write and error.startswith(_CRASHED)
        return Outcome(call, error=error, unknown=crashed)
    payload = _payload(result)
    gate = _gate_result(call.tool, payload)
    unknown = (
        gate is not None
        and gate.status is GateStatus.FAILED
        and _MAYBE_APPLIED in (gate.error or "")
    )
    return Outcome(call, payload=payload, gate=gate, unknown=unknown)


def _gate_result(tool: str, payload: dict[str, Any]) -> GateResult | None:
    """Parse a gate decision. A plain ERP record is not one and returns None."""
    if tool not in WRITE_TOOLS:
        return None
    if "verdict" not in payload and _RECORD_IDS & set(payload):
        return None
    try:
        return GateResult.model_validate(payload)
    except ValidationError as exc:
        raise ServiceError(
            f"unreadable gate result for {tool} ({exc.error_count()} errors)"
        ) from exc


class MeteredLLM:
    """Wraps a client to total usage, including retries, and cap the call count."""

    def __init__(self, inner: LLMClient, max_calls: int = MAX_LLM_CALLS) -> None:
        self._inner = inner
        self._left = max_calls
        self.usage = Usage()

    @property
    def info(self) -> ModelInfo:
        """Identity of the wrapped model."""
        return self._inner.info

    def chat(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSpec] | None = None,
        schema: dict[str, Any] | None = None,
        seed: int | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        """Forward one request if any allowance is left."""
        if self._left <= 0:
            raise StepLimitExceeded("the run used all its model calls")
        self._left -= 1
        reply = self._inner.chat(
            messages, tools=tools, schema=schema, seed=seed, max_tokens=max_tokens
        )
        self.usage = add_usage(self.usage, reply.usage)
        return reply


@dataclass
class Run:
    """Everything an agent needs for one request."""

    tools: Toolbox
    llm: MeteredLLM
    seed: int
    native_tools: bool = True

    async def chat(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> LLMResponse:
        """Ask for tool calls or text, without blocking the event loop."""
        return await asyncio.to_thread(
            self.llm.chat, list(messages), tools=tools, seed=self.seed
        )

    async def ask[T: BaseModel](self, messages: Sequence[Message], model: type[T]) -> T:
        """Ask for a validated object, without blocking the event loop."""
        parsed, _ = await asyncio.to_thread(
            complete_json, self.llm, list(messages), model, seed=self.seed
        )
        return parsed
