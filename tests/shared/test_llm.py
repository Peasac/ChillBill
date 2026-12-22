"""Unit tests for the provider layer. All HTTP is mocked."""

import json

import httpx
import pytest
from pydantic import BaseModel

from shared import llm
from shared.contracts import Usage
from shared.llm import (
    BudgetExceeded,
    FakeLLM,
    GeminiClient,
    LLMError,
    LLMResponse,
    Message,
    OllamaClient,
    ToolRequest,
    ToolSpec,
    complete_json,
    get_client,
)

USER = [Message(role="user", content="hi")]
TOOL = ToolSpec(name="get_po", description="d")


class Answer(BaseModel):
    ok: bool


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("OLLAMA_API_KEY", "OLLAMA_NUM_CTX", "LLM_THINK", "LLM_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    yield
    llm.set_budget_hooks(None, None)


def ollama(chat, seen=None, caps=("tools", "thinking")):
    def handler(request):
        if request.url.path == "/api/show":
            return httpx.Response(
                200,
                json={
                    "details": {"quantization_level": "Q4_K_M"},
                    "capabilities": list(caps),
                },
            )
        if seen is not None:
            seen.append(json.loads(request.content))
        return chat if isinstance(chat, httpx.Response) else chat(request)

    return OllamaClient("m", transport=httpx.MockTransport(handler))


def test_ollama_tool_call_and_identity():
    seen = []
    reply = {
        "message": {
            "tool_calls": [
                {"function": {"name": "get_po", "arguments": {"po_id": "PO-1"}}}
            ]
        },
        "prompt_eval_count": 5,
        "eval_count": 2,
    }
    client = ollama(httpx.Response(200, json=reply), seen)
    result = client.chat(USER, tools=[TOOL], seed=7)
    assert result.tool_requests[0].args == {"po_id": "PO-1"}
    assert result.usage == Usage(calls=1, input_tokens=5, output_tokens=2)
    assert seen[0]["options"]["seed"] == 7
    assert seen[0]["think"] is False
    assert client.info.quantization == "Q4_K_M"


def test_ollama_shows_the_schema_to_the_model_without_changing_the_history():
    seen = []
    client = ollama(httpx.Response(200, json={"message": {"content": "{}"}}), seen)
    history = [Message(role="user", content="hi")]
    client.chat(history, schema=Answer.model_json_schema())
    assert seen[0]["format"] == Answer.model_json_schema()
    assert '"ok"' in seen[0]["messages"][-1]["content"]
    assert history[0].content == "hi"


def test_ollama_context_overflow_is_an_error(monkeypatch):
    monkeypatch.setenv("OLLAMA_NUM_CTX", "2000")
    reply = {"message": {"content": "x"}, "prompt_eval_count": 1500, "eval_count": 1}
    with pytest.raises(LLMError, match="num_ctx"):
        ollama(httpx.Response(200, json=reply)).chat(USER)


def test_retries_server_errors_but_not_client_errors():
    calls = []

    def flaky(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"message": {"content": "ok"}})

    assert ollama(flaky).chat(USER).content == "ok"
    seen = []
    with pytest.raises(LLMError, match="400"):
        ollama(httpx.Response(400, text="bad"), seen).chat(USER)
    assert len(seen) == 1


def test_budget_guard_stops_the_call_before_it_is_sent():
    def guard():
        raise BudgetExceeded("cap")

    llm.set_budget_hooks(guard, None)
    seen = []
    with pytest.raises(BudgetExceeded):
        ollama(httpx.Response(200, json={}), seen).chat(USER)
    assert seen == []


def test_usage_hook_receives_cost(monkeypatch):
    monkeypatch.setenv("LLM_PRICE_IN_PER_M", "1.0")
    monkeypatch.setenv("LLM_PRICE_OUT_PER_M", "2.0")
    got = []
    llm.set_budget_hooks(None, got.append)
    reply = {"message": {}, "prompt_eval_count": 1000, "eval_count": 500}
    ollama(httpx.Response(200, json=reply)).chat(USER)
    assert got[0].cost_usd == pytest.approx(0.002)


def test_gemini_round_trip(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    seen = []

    def handler(request):
        seen.append(request)
        part = {
            "functionCall": {"name": "get_po", "args": {"po_id": "PO-1"}},
            "thoughtSignature": "sig",
        }
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [part]}}],
                "usageMetadata": {
                    "promptTokenCount": 3,
                    "candidatesTokenCount": 4,
                    "thoughtsTokenCount": 5,
                },
            },
        )

    client = GeminiClient("g", transport=httpx.MockTransport(handler))
    messages = [Message(role="system", content="sys"), *USER]
    reply = client.chat(messages, tools=[TOOL])
    assert reply.usage.output_tokens == 9
    messages += [
        reply.as_message(),
        Message(role="tool", tool_name="get_po", content="{}"),
    ]
    client.chat(messages, schema={"type": "object"})
    body = json.loads(seen[1].content)
    assert seen[1].headers["x-goog-api-key"] == "test-key"
    assert "test-key" not in str(seen[1].url)
    assert body["systemInstruction"]["parts"][0]["text"] == "sys"
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    assert body["contents"][1]["parts"][0]["thoughtSignature"] == "sig"
    assert body["generationConfig"]["responseJsonSchema"] == {"type": "object"}


def test_gemini_needs_a_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("AGENT_MODEL", "g")
    with pytest.raises(LLMError, match="GEMINI_API_KEY"):
        get_client("agent")


def test_get_client_requires_model(monkeypatch):
    monkeypatch.delenv("JUDGE_MODEL", raising=False)
    with pytest.raises(LLMError, match="JUDGE_MODEL"):
        get_client("judge")


def test_complete_json_retries_then_succeeds_and_sums_usage():
    bad = LLMResponse(content="nope", usage=Usage(calls=1))
    good = LLMResponse(content='{"ok": true}', usage=Usage(calls=1))
    fake = FakeLLM([bad, good])
    answer, usage = complete_json(fake, USER, Answer)
    assert answer.ok and usage.calls == 2
    assert "Invalid reply" in fake.requests[1][-1].content


def test_complete_json_gives_up_loudly():
    with pytest.raises(LLMError, match="Answer"):
        complete_json(FakeLLM(["{}", "{}", "{}"]), USER, Answer)


def test_reply_keeps_tool_requests_in_history():
    request = ToolRequest(id="1", name="t")
    assert LLMResponse(tool_requests=[request]).as_message().tool_requests == [request]
