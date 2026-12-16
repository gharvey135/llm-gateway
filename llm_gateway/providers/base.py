"""Provider interface. Every upstream model API is wrapped in an adapter that
speaks these types, so the gateway core never sees provider-specific JSON."""

from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Protocol, Union


@dataclass(frozen=True)
class ProviderRequest:
    model: str
    messages: list[dict]
    system: str | None = None
    max_tokens: int = 1024
    temperature: float | None = None
    request_id: str = ""


@dataclass
class ProviderResponse:
    text: str
    input_tokens: int
    output_tokens: int
    model: str
    stop_reason: str | None = None


@dataclass
class TextDelta:
    text: str


@dataclass
class StreamUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None


StreamEvent = Union[TextDelta, StreamUsage]


class ProviderError(Exception):
    """Raised by adapters. `retryable` decides whether the gateway falls back."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool, kind: str) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.kind = kind  # rate_limited | server_error | timeout | connection | client_error | stream_cut


def classify_status(status: int, message: str) -> ProviderError:
    if status == 429:
        return ProviderError(message, status=status, retryable=True, kind="rate_limited")
    if status >= 500:
        return ProviderError(message, status=status, retryable=True, kind="server_error")
    return ProviderError(message, status=status, retryable=False, kind="client_error")


def timeout_error(message: str = "upstream timed out") -> ProviderError:
    return ProviderError(message, status=None, retryable=True, kind="timeout")


class Provider(Protocol):
    name: str

    async def complete(self, req: ProviderRequest, timeout_s: float) -> ProviderResponse: ...

    def stream(self, req: ProviderRequest, timeout_s: float) -> AsyncIterator[StreamEvent]: ...
