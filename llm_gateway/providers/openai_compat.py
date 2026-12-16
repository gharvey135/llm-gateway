"""Adapter for any OpenAI-compatible /chat/completions endpoint (vLLM, a cloud
provider's compatibility layer, an internal model server, etc.)."""

from __future__ import annotations

import json
from typing import AsyncIterator

import httpx

from .base import (
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    StreamEvent,
    StreamUsage,
    TextDelta,
    classify_status,
    timeout_error,
)


class OpenAICompatProvider:
    def __init__(
        self,
        name: str,
        api_key: str,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.name = name
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    def _client(self, timeout_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_s,
            transport=self._transport,
            headers={"authorization": f"Bearer {self._api_key}", "content-type": "application/json"},
        )

    @staticmethod
    def _body(req: ProviderRequest, stream: bool) -> dict:
        messages = list(req.messages)
        if req.system:
            messages = [{"role": "system", "content": req.system}, *messages]
        body: dict = {"model": req.model, "messages": messages, "max_tokens": req.max_tokens}
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        return body

    async def complete(self, req: ProviderRequest, timeout_s: float) -> ProviderResponse:
        try:
            async with self._client(timeout_s) as client:
                resp = await client.post("/chat/completions", json=self._body(req, stream=False))
        except httpx.TimeoutException as exc:
            raise timeout_error(f"{self.name}: {type(exc).__name__}") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"{self.name}: {type(exc).__name__}", retryable=True, kind="connection") from exc
        if resp.status_code != 200:
            raise classify_status(resp.status_code, f"{self.name}: HTTP {resp.status_code}")
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        usage = data.get("usage") or {}
        return ProviderResponse(
            text=(choice.get("message") or {}).get("content") or "",
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
            model=data.get("model", req.model),
            stop_reason=choice.get("finish_reason"),
        )

    async def stream(self, req: ProviderRequest, timeout_s: float) -> AsyncIterator[StreamEvent]:
        usage: StreamUsage = StreamUsage()
        try:
            async with self._client(timeout_s) as client:
                async with client.stream("POST", "/chat/completions", json=self._body(req, stream=True)) as resp:
                    if resp.status_code != 200:
                        await resp.aread()
                        raise classify_status(resp.status_code, f"{self.name}: HTTP {resp.status_code}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        if not payload:
                            continue
                        chunk = json.loads(payload)
                        for choice in chunk.get("choices") or []:
                            text = (choice.get("delta") or {}).get("content")
                            if text:
                                yield TextDelta(text)
                        if chunk.get("usage"):
                            u = chunk["usage"]
                            usage = StreamUsage(u.get("prompt_tokens"), u.get("completion_tokens"))
        except httpx.TimeoutException as exc:
            raise timeout_error(f"{self.name}: {type(exc).__name__}") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"{self.name}: {type(exc).__name__}", retryable=True, kind="connection") from exc
        yield usage
