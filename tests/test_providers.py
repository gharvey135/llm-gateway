"""Adapters are tested against httpx.MockTransport: no network."""

import asyncio
import json

import httpx
import pytest

from llm_gateway.providers import (
    AnthropicProvider,
    OpenAICompatProvider,
    ProviderError,
    ProviderRequest,
    StreamUsage,
    TextDelta,
)

REQ = ProviderRequest(model="m1", messages=[{"role": "user", "content": "hi"}], system="be brief",
                      max_tokens=50, temperature=0)


def collect(agen):
    async def go():
        return [e async for e in agen]

    return asyncio.run(go())


def sse(*events) -> bytes:
    return "".join(f"event: x\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def test_anthropic_complete_sends_key_and_parses_usage():
    seen = {}

    def handler(request: httpx.Request):
        seen["key"] = request.headers["x-api-key"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "m1", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "Hello"}, {"type": "text", "text": " there"}],
            "usage": {"input_tokens": 12, "output_tokens": 3},
        })

    p = AnthropicProvider("anthropic", "real-key", transport=httpx.MockTransport(handler))
    r = asyncio.run(p.complete(REQ, 5))
    assert (r.text, r.input_tokens, r.output_tokens) == ("Hello there", 12, 3)
    assert seen["key"] == "real-key"
    assert seen["body"]["system"] == "be brief" and seen["body"]["max_tokens"] == 50


@pytest.mark.parametrize("status,retryable,kind", [(429, True, "rate_limited"), (529, True, "server_error"),
                                                   (500, True, "server_error"), (400, False, "client_error")])
def test_anthropic_errors_are_classified(status, retryable, kind):
    p = AnthropicProvider("anthropic", "k", transport=httpx.MockTransport(lambda r: httpx.Response(status, json={})))
    with pytest.raises(ProviderError) as e:
        asyncio.run(p.complete(REQ, 5))
    assert (e.value.retryable, e.value.kind) == (retryable, kind)


def test_anthropic_timeout_is_retryable():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    p = AnthropicProvider("anthropic", "k", transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError) as e:
        asyncio.run(p.complete(REQ, 5))
    assert e.value.kind == "timeout" and e.value.retryable


def test_anthropic_stream_parses_deltas_and_usage():
    body = sse(
        {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}},
        {"type": "message_delta", "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    )
    p = AnthropicProvider("anthropic", "k", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    events = collect(p.stream(REQ, 5))
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["Hel", "lo"]
    assert events[-1] == StreamUsage(9, 2)


def test_openai_compat_complete_puts_system_first():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "m1", "choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 1},
        })

    p = OpenAICompatProvider("backup", "k2", "http://backup.internal/v1", transport=httpx.MockTransport(handler))
    r = asyncio.run(p.complete(REQ, 5))
    assert (r.text, r.input_tokens, r.output_tokens) == ("Hi", 7, 1)
    assert seen["auth"] == "Bearer k2"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "be brief"}


def test_openai_compat_stream():
    body = (
        b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"B"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\n'
        b"data: [DONE]\n\n"
    )
    p = OpenAICompatProvider("backup", "k", "http://x/v1",
                             transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    events = collect(p.stream(REQ, 5))
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["A", "B"]
    assert events[-1] == StreamUsage(4, 2)


def test_openai_compat_stream_error_status():
    p = OpenAICompatProvider("backup", "k", "http://x/v1",
                             transport=httpx.MockTransport(lambda r: httpx.Response(503, content=b"down")))
    with pytest.raises(ProviderError) as e:
        collect(p.stream(REQ, 5))
    assert e.value.retryable
