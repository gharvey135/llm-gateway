"""Provider adapters and the factory that builds them from config."""

from __future__ import annotations

import os
from typing import Mapping

from ..config import ProviderConfig
from .anthropic import AnthropicProvider
from .base import (
    Provider,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    StreamEvent,
    StreamUsage,
    TextDelta,
)
from .fake import FakeProvider, FaultWindow
from .openai_compat import OpenAICompatProvider

__all__ = [
    "AnthropicProvider",
    "FakeProvider",
    "FaultWindow",
    "OpenAICompatProvider",
    "Provider",
    "ProviderError",
    "ProviderRequest",
    "ProviderResponse",
    "StreamEvent",
    "StreamUsage",
    "TextDelta",
    "build_providers",
]


def build_providers(
    configs: Mapping[str, ProviderConfig], clock=None, env: Mapping[str, str] | None = None
) -> tuple[dict[str, Provider], dict[str, str]]:
    """Returns (enabled providers, {disabled provider name: reason}).

    A provider whose credentials are missing is disabled rather than fatal, so
    the gateway can start with only some providers configured. Requests skip
    disabled providers in their fallback chain."""
    env = os.environ if env is None else env
    enabled: dict[str, Provider] = {}
    disabled: dict[str, str] = {}
    for name, cfg in configs.items():
        opts = cfg.options
        if cfg.type == "fake":
            enabled[name] = FakeProvider(
                name,
                clock=clock,
                latency_s=float(opts.get("latency_s", 0.0)),
                model_latency_s=opts.get("model_latency_s"),
                per_output_token_s=float(opts.get("per_output_token_s", 0.0)),
            )
            continue
        key_env = opts.get("api_key_env", "ANTHROPIC_API_KEY" if cfg.type == "anthropic" else None)
        api_key = env.get(key_env) if key_env else None
        if not api_key:
            disabled[name] = f"environment variable {key_env} is not set"
            continue
        if cfg.type == "anthropic":
            enabled[name] = AnthropicProvider(name, api_key, opts.get("base_url", "https://api.anthropic.com"))
        else:
            base_url = opts.get("base_url") or env.get(opts.get("base_url_env", ""), "")
            if not base_url:
                disabled[name] = "no base_url or base_url_env configured"
                continue
            enabled[name] = OpenAICompatProvider(name, api_key, base_url)
    return enabled, disabled
