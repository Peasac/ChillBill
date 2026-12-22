"""Provider-agnostic LLM layer used by the agents, the verifier and the evals.

Select a provider with ``LLM_PROVIDER`` (``ollama`` or ``gemini``) and models with
``AGENT_MODEL``, ``VERIFIER_MODEL`` and ``JUDGE_MODEL``. Switching provider needs only
environment changes.

    client = get_client("verifier")
    reply = client.chat([Message(role="user", content="hi")])
    parsed = complete_json(client, messages, MyModel)

Tests use ``FakeLLM`` and never touch the network.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

from shared.contracts import ModelInfo, Usage

Role = Literal["agent", "verifier", "judge"]


class LLMError(RuntimeError):
    """The provider failed, or never produced valid output."""


class BudgetExceeded(LLMError):
    """A budget guard refused the call before it was sent."""


class ToolSpec(BaseModel):
    """A tool offered to the model. ``parameters`` is a JSON Schema object."""

    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})


class ToolRequest(BaseModel):
    """A tool call the model wants to make."""

    id: str
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    provider_data: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    """One conversation turn. Tool results use role ``tool`` and set ``tool_name``."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_requests: list[ToolRequest] = Field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None


class LLMResponse(BaseModel):
    """A model reply."""

    content: str = ""
    tool_requests: list[ToolRequest] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    truncated: bool = False

    def as_message(self) -> Message:
        """Return this reply as an assistant turn to append to the history."""
        return Message(
            role="assistant", content=self.content, tool_requests=self.tool_requests
        )


class LLMClient(Protocol):
    """What callers may rely on."""

    @property
    def info(self) -> ModelInfo:
        """Exact model identity, recorded with every eval result."""
        ...

    def chat(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSpec] | None = None,
        schema: dict[str, Any] | None = None,
        seed: int | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        """Send one request. ``schema`` constrains the reply to JSON."""
        ...


BudgetGuard = Callable[[], None]
UsageHook = Callable[[Usage], None]

_guard: BudgetGuard | None = None
_hook: UsageHook | None = None


def set_budget_hooks(guard: BudgetGuard | None, on_usage: UsageHook | None) -> None:
    """Install process-wide hooks.

    ``guard`` runs before every real call and raises ``BudgetExceeded`` to stop it;
    ``on_usage`` receives the usage of each completed call.
    """
    global _guard, _hook
    _guard, _hook = guard, on_usage


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name) or default)


class _HttpClient:
    """Shared request handling: budget hooks, retries and cost accounting."""

    def __init__(self, model: str, transport: httpx.BaseTransport | None) -> None:
        self.model = model
        self._http = httpx.Client(
            timeout=_env_float("LLM_TIMEOUT_S", 180.0), transport=transport
        )

    def _post(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
        error = "no attempt made"
        for _ in range(3):
            # Each attempt counts: a provider may bill one that failed or timed out.
            if _guard is not None:
                _guard()
            try:
                reply = self._http.post(url, json=body, headers=headers)
            except httpx.TransportError as exc:
                error = type(exc).__name__
                continue
            if reply.status_code == 429 or reply.status_code >= 500:
                error = f"HTTP {reply.status_code}"
                continue
            if reply.is_error:
                raise LLMError(f"HTTP {reply.status_code}: {reply.text[:300]}")
            return reply.json()
        raise LLMError(f"{self.model} unavailable after 3 attempts: {error}")

    def _usage(self, tokens_in: int, tokens_out: int) -> Usage:
        cost = (
            tokens_in * _env_float("LLM_PRICE_IN_PER_M", 0.0)
            + tokens_out * _env_float("LLM_PRICE_OUT_PER_M", 0.0)
        ) / 1_000_000
        usage = Usage(
            calls=1, input_tokens=tokens_in, output_tokens=tokens_out, cost_usd=cost
        )
        if _hook is not None:
            _hook(usage)
        return usage


class OllamaClient(_HttpClient):
    """Ollama ``/api/chat``, local or cloud."""

    def __init__(
        self, model: str, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        super().__init__(model, transport)
        host = os.environ.get("OLLAMA_HOST") or "http://localhost:11434"
        self._host = (host if "://" in host else f"http://{host}").rstrip("/")
        key = os.environ.get("OLLAMA_API_KEY")
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._details: dict[str, Any] | None = None

    def _show(self) -> dict[str, Any]:
        if self._details is None:
            reply = self._http.post(
                f"{self._host}/api/show",
                json={"model": self.model},
                headers=self._headers,
            )
            if reply.is_error:
                raise LLMError(f"cannot inspect {self.model}: HTTP {reply.status_code}")
            self._details = dict(reply.json())
        return self._details

    @property
    def info(self) -> ModelInfo:
        """Model identity, with the quantization reported by the server."""
        details = self._show().get("details") or {}
        return ModelInfo(
            provider="ollama",
            model=self.model,
            quantization=details.get("quantization_level"),
        )

    def chat(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSpec] | None = None,
        schema: dict[str, Any] | None = None,
        seed: int | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        """Send one request to ``/api/chat``."""
        num_ctx = int(os.environ.get("OLLAMA_NUM_CTX") or 16384)
        options: dict[str, Any] = {
            "temperature": _env_float("LLM_TEMPERATURE", 0.0),
            "num_ctx": num_ctx,
            "num_predict": max_tokens,
        }
        if seed is not None:
            options["seed"] = seed
        body: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "options": options,
            "messages": [self._encode(m) for m in messages],
            "keep_alive": "15m",
        }
        if "thinking" in (self._show().get("capabilities") or []):
            body["think"] = os.environ.get("LLM_THINK", "0") == "1"
        if tools:
            body["tools"] = [
                {"type": "function", "function": t.model_dump()} for t in tools
            ]
        if schema is not None:
            # ``format`` only constrains decoding. The model never sees the field names
            # or descriptions unless they are in the prompt too.
            body["format"] = schema
            body["messages"][-1]["content"] += (
                "\n\nAnswer with one JSON object that follows this JSON Schema:\n"
                + json.dumps(schema, separators=(",", ":"))
            )
        data = self._post(f"{self._host}/api/chat", body, self._headers)
        tokens_in = int(data.get("prompt_eval_count") or 0)
        tokens_out = int(data.get("eval_count") or 0)
        usage = self._usage(tokens_in, tokens_out)
        if tokens_in + max_tokens > num_ctx:
            # Ollama silently drops the oldest tokens on overflow. A verifier must
            # never judge on partial evidence, so fail instead.
            raise LLMError(
                f"prompt of {tokens_in} tokens leaves no room in num_ctx={num_ctx}"
            )
        message = data.get("message") or {}
        requests = [
            ToolRequest(
                id=call.get("id") or f"call_{i}",
                name=call["function"]["name"],
                args=call["function"].get("arguments") or {},
            )
            for i, call in enumerate(message.get("tool_calls") or [])
        ]
        return LLMResponse(
            content=message.get("content") or "",
            tool_requests=requests,
            usage=usage,
            truncated=data.get("done_reason") == "length",
        )

    @staticmethod
    def _encode(message: Message) -> dict[str, Any]:
        out: dict[str, Any] = {"role": message.role, "content": message.content}
        if message.tool_requests:
            out["tool_calls"] = [
                {"id": r.id, "function": {"name": r.name, "arguments": r.args}}
                for r in message.tool_requests
            ]
        if message.role == "tool":
            out["tool_name"] = message.tool_name
            if message.tool_call_id:
                out["tool_call_id"] = message.tool_call_id
        return out


class GeminiClient(_HttpClient):
    """Gemini ``generateContent`` REST API."""

    def __init__(
        self, model: str, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        super().__init__(model, transport)
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise LLMError("GEMINI_API_KEY is not set")
        self._headers = {"x-goog-api-key": key}
        self._base = (
            os.environ.get("GEMINI_BASE_URL")
            or "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")

    @property
    def info(self) -> ModelInfo:
        """Model identity. Hosted models report no quantization."""
        return ModelInfo(provider="gemini", model=self.model)

    def chat(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSpec] | None = None,
        schema: dict[str, Any] | None = None,
        seed: int | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        """Send one ``generateContent`` request."""
        config: dict[str, Any] = {
            "temperature": _env_float("LLM_TEMPERATURE", 0.0),
            "maxOutputTokens": max_tokens,
        }
        if seed is not None:
            config["seed"] = seed
        if schema is not None:
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = schema
        body: dict[str, Any] = {
            "contents": self._contents(messages),
            "generationConfig": config,
        }
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parametersJsonSchema": t.parameters,
                        }
                        for t in tools
                    ]
                }
            ]
        url = f"{self._base}/models/{self.model}:generateContent"
        data = self._post(url, body, self._headers)
        meta = data.get("usageMetadata") or {}
        usage = self._usage(
            int(meta.get("promptTokenCount") or 0),
            int(meta.get("candidatesTokenCount") or 0)
            + int(meta.get("thoughtsTokenCount") or 0),
        )
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMError(f"no candidates returned: {data.get('promptFeedback')}")
        text: list[str] = []
        requests: list[ToolRequest] = []
        for part in (candidates[0].get("content") or {}).get("parts") or []:
            if "functionCall" in part:
                call = part["functionCall"]
                extra = {k: v for k, v in part.items() if k == "thoughtSignature"}
                requests.append(
                    ToolRequest(
                        id=call.get("id") or f"call_{len(requests)}",
                        name=call["name"],
                        args=call.get("args") or {},
                        provider_data=extra,
                    )
                )
            elif "text" in part and not part.get("thought"):
                text.append(part["text"])
        return LLMResponse(
            content="".join(text),
            tool_requests=requests,
            usage=usage,
            truncated=candidates[0].get("finishReason") == "MAX_TOKENS",
        )

    @staticmethod
    def _contents(messages: Sequence[Message]) -> list[dict[str, Any]]:
        contents: list[dict[str, Any]] = []
        for message in messages:
            if message.role == "system":
                continue
            parts: list[dict[str, Any]] = []
            if message.role == "tool":
                parts.append(
                    {
                        "functionResponse": {
                            "name": message.tool_name,
                            "response": {"result": message.content},
                        }
                    }
                )
            elif message.content:
                parts.append({"text": message.content})
            for request in message.tool_requests:
                call = {"name": request.name, "args": request.args}
                parts.append({"functionCall": call, **request.provider_data})
            role = "model" if message.role == "assistant" else "user"
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            elif parts:
                contents.append({"role": role, "parts": parts})
        return contents


class FakeLLM:
    """Scripted client for unit tests: replays responses and records requests.

    A scripted exception is raised instead of returned.
    """

    def __init__(self, script: Sequence[LLMResponse | str | Exception]) -> None:
        self._script = list(script)
        self.requests: list[list[Message]] = []

    @property
    def info(self) -> ModelInfo:
        """Identity that can never be mistaken for a real model."""
        return ModelInfo(provider="fake", model="fake")

    def chat(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSpec] | None = None,
        schema: dict[str, Any] | None = None,
        seed: int | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        """Return the next scripted response."""
        self.requests.append(list(messages))
        if not self._script:
            raise AssertionError("FakeLLM script exhausted")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMResponse(content=item) if isinstance(item, str) else item


def get_client(role: Role) -> LLMClient:
    """Build the client for a role from the environment."""
    provider = (os.environ.get("LLM_PROVIDER") or "ollama").lower()
    name = f"{role.upper()}_MODEL"
    model = os.environ.get(name)
    if not model:
        raise LLMError(f"{name} is not set")
    if provider == "ollama":
        return OllamaClient(model)
    if provider == "gemini":
        return GeminiClient(model)
    raise LLMError(f"unknown LLM_PROVIDER {provider!r}")


def add_usage(a: Usage, b: Usage) -> Usage:
    """Return the sum of two usage records."""
    return Usage(
        calls=a.calls + b.calls,
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cost_usd=a.cost_usd + b.cost_usd,
    )


def complete_json[T: BaseModel](
    client: LLMClient,
    messages: Sequence[Message],
    model: type[T],
    *,
    seed: int | None = None,
    max_tokens: int = 1024,
    retries: int = 2,
) -> tuple[T, Usage]:
    """Get a reply validated as ``model``, feeding validation errors back on retry.

    Returns the parsed object and the usage of every attempt. Raises ``LLMError`` when
    all attempts are invalid, so callers must choose a safe fallback explicitly.
    """
    schema = model.model_json_schema()
    history = list(messages)
    total = Usage()
    problem = ""
    for _ in range(retries + 1):
        reply = client.chat(history, schema=schema, seed=seed, max_tokens=max_tokens)
        total = add_usage(total, reply.usage)
        try:
            return model.model_validate(json.loads(reply.content)), total
        except (json.JSONDecodeError, ValidationError) as exc:
            problem = "output hit the token limit" if reply.truncated else str(exc)
            history += [
                reply.as_message(),
                Message(
                    role="user",
                    content=f"Invalid reply: {problem[:500]}\nReturn only valid JSON.",
                ),
            ]
    raise LLMError(f"no valid {model.__name__} after {retries + 1} tries: {problem}")
