"""Adapter for the Anthropic Messages API."""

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

API_VERSION = "2023-06-01"


class AnthropicProvider:
    def __init__(
        self,
        name: str,
        api_key: str,
        base_url: str = "https://api.anthropic.com",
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
            headers={
                "x-api-key": self._api_key,
                "anthropic-version": API_VERSION,
                "content-type": "application/json",
            },
        )

    @staticmethod
    def _body(req: ProviderRequest, stream: bool) -> dict:
        body: dict = {"model": req.model, "max_tokens": req.max_tokens, "messages": req.messages}
        if req.system:
            body["system"] = req.system
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if stream:
            body["stream"] = True
        return body

    async def complete(self, req: ProviderRequest, timeout_s: float) -> ProviderResponse:
        try:
            async with self._client(timeout_s) as client:
                resp = await client.post("/v1/messages", json=self._body(req, stream=False))
        except httpx.TimeoutException as exc:
            raise timeout_error(f"{self.name}: {type(exc).__name__}") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"{self.name}: {type(exc).__name__}", retryable=True, kind="connection") from exc
        if resp.status_code != 200:
            raise classify_status(resp.status_code, f"{self.name}: HTTP {resp.status_code}")
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return ProviderResponse(
            text=text,
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            model=data.get("model", req.model),
            stop_reason=data.get("stop_reason"),
        )

    async def stream(self, req: ProviderRequest, timeout_s: float) -> AsyncIterator[StreamEvent]:
        input_tokens: int | None = None
        output_tokens: int | None = None
        try:
            async with self._client(timeout_s) as client:
                async with client.stream("POST", "/v1/messages", json=self._body(req, stream=True)) as resp:
                    if resp.status_code != 200:
                        await resp.aread()
                        raise classify_status(resp.status_code, f"{self.name}: HTTP {resp.status_code}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload:
                            continue
                        event = json.loads(payload)
                        etype = event.get("type")
                        if etype == "message_start":
                            input_tokens = event.get("message", {}).get("usage", {}).get("input_tokens")
                        elif etype == "content_block_delta":
                            delta = event.get("delta", {})
                            if delta.get("type") == "text_delta":
                                yield TextDelta(delta.get("text", ""))
                        elif etype == "message_delta":
                            output_tokens = event.get("usage", {}).get("output_tokens", output_tokens)
                        elif etype == "error":
                            raise ProviderError(
                                f"{self.name}: stream error {event.get('error', {}).get('type')}",
                                retryable=True,
                                kind="stream_cut",
                            )
        except httpx.TimeoutException as exc:
            raise timeout_error(f"{self.name}: {type(exc).__name__}") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"{self.name}: {type(exc).__name__}", retryable=True, kind="connection") from exc
        yield StreamUsage(input_tokens=input_tokens, output_tokens=output_tokens)
