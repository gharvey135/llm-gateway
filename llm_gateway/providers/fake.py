"""A deterministic in-process provider. Used by the quickstart, the tests and
the traffic simulation. It can be told to fail, slow down, rate-limit, or cut
streams, either right now (`mode`) or during scheduled fault windows."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import AsyncIterator

from ..clock import SystemClock
from .base import (
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    StreamEvent,
    StreamUsage,
    TextDelta,
    timeout_error,
)

MODES = ("ok", "down", "rate_limited", "slow", "bad_request")


@dataclass
class FaultWindow:
    start: float  # clock.time() at which the fault begins
    end: float
    mode: str  # one of MODES other than "ok"
    latency_s: float = 60.0  # only used for "slow"


def _h(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


class FakeProvider:
    def __init__(
        self,
        name: str,
        *,
        clock=None,
        latency_s: float = 0.0,
        model_latency_s: dict[str, float] | None = None,
        per_output_token_s: float = 0.0,
        faults: list[FaultWindow] | None = None,
        stream_cut_every: int = 0,
        report_stream_usage: bool = True,
    ) -> None:
        self.name = name
        self.clock = clock or SystemClock()
        self.latency_s = latency_s
        self.model_latency_s = model_latency_s or {}
        self.per_output_token_s = per_output_token_s
        self.faults = faults or []
        self.stream_cut_every = stream_cut_every
        self.report_stream_usage = report_stream_usage
        self.mode = "ok"
        self.calls = 0
        self.calls_by_model: dict[str, int] = {}

    # -- behaviour -----------------------------------------------------------------
    def current_mode(self) -> tuple[str, float]:
        if self.mode != "ok":
            return self.mode, 60.0
        now = self.clock.time()
        for w in self.faults:
            if w.start <= now < w.end:
                return w.mode, w.latency_s
        return "ok", 0.0

    @staticmethod
    def _prompt_text(req: ProviderRequest) -> str:
        parts = [req.system or ""]
        for m in req.messages:
            content = m.get("content", "")
            parts.append(content if isinstance(content, str) else str(content))
        return "\n".join(parts)

    def _shape(self, req: ProviderRequest) -> tuple[int, int, str]:
        prompt = self._prompt_text(req)
        input_tokens = max(1, (len(prompt) + 3) // 4)
        output_tokens = min(req.max_tokens, 40 + _h(prompt + req.model) % 260)
        words = ["ok"] * output_tokens
        text = f"[{self.name}/{req.model}] " + " ".join(words[: max(0, output_tokens - 4)])
        return input_tokens, output_tokens, text

    def _latency(self, req: ProviderRequest, output_tokens: int) -> float:
        base = self.model_latency_s.get(req.model, self.latency_s)
        return base + self.per_output_token_s * output_tokens

    async def _apply_mode(self, timeout_s: float) -> None:
        mode, slow_latency = self.current_mode()
        if mode == "down":
            await self.clock.sleep(0.05)
            raise ProviderError(f"{self.name}: HTTP 503", status=503, retryable=True, kind="server_error")
        if mode == "rate_limited":
            await self.clock.sleep(0.02)
            raise ProviderError(f"{self.name}: HTTP 429", status=429, retryable=True, kind="rate_limited")
        if mode == "bad_request":
            raise ProviderError(f"{self.name}: HTTP 400", status=400, retryable=False, kind="client_error")
        if mode == "slow":
            if slow_latency >= timeout_s:
                await self.clock.sleep(timeout_s)
                raise timeout_error(f"{self.name}: timed out after {timeout_s}s")
            await self.clock.sleep(slow_latency)

    def _count(self, req: ProviderRequest) -> None:
        self.calls += 1
        self.calls_by_model[req.model] = self.calls_by_model.get(req.model, 0) + 1

    # -- Provider interface --------------------------------------------------------
    async def complete(self, req: ProviderRequest, timeout_s: float) -> ProviderResponse:
        self._count(req)
        await self._apply_mode(timeout_s)
        input_tokens, output_tokens, text = self._shape(req)
        latency = self._latency(req, output_tokens)
        if latency >= timeout_s:
            await self.clock.sleep(timeout_s)
            raise timeout_error(f"{self.name}: timed out after {timeout_s}s")
        await self.clock.sleep(latency)
        return ProviderResponse(text, input_tokens, output_tokens, req.model, "end_turn")

    async def stream(self, req: ProviderRequest, timeout_s: float) -> AsyncIterator[StreamEvent]:
        self._count(req)
        await self._apply_mode(timeout_s)
        input_tokens, output_tokens, text = self._shape(req)
        latency = self._latency(req, output_tokens)
        chunks = [text[i : i + 24] for i in range(0, len(text), 24)] or [""]
        cut = self.stream_cut_every and _h(req.request_id) % self.stream_cut_every == 0
        step = latency / len(chunks)
        for i, chunk in enumerate(chunks):
            if cut and i == len(chunks) // 2:
                raise ProviderError(f"{self.name}: stream reset by peer", retryable=True, kind="stream_cut")
            await self.clock.sleep(step)
            yield TextDelta(chunk)
        if self.report_stream_usage:
            yield StreamUsage(input_tokens, output_tokens)
        else:
            yield StreamUsage(None, None)
