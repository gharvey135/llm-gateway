from __future__ import annotations

import asyncio
import copy

import pytest

from llm_gateway import ChatRequest, Gateway, parse_config
from llm_gateway.clock import VirtualClock
from llm_gateway.keys import hash_key
from llm_gateway.providers import FakeProvider

KEYS = {
    "alpha": "gw-test-alpha-000000000001",
    "beta": "gw-test-beta-0000000000002",
    "legal": "gw-test-legal-000000000003",
}

BASE_CONFIG = {
    "server": {"max_attempts": 3, "request_timeout_s": 5, "retry_budget_ratio": 0.2, "retry_budget_capacity": 20},
    "breaker": {"failure_threshold": 3, "cooldown_s": 30},
    "cache": {"enabled": True, "ttl_s": 600, "max_entries": 100},
    "providers": {"primary": {"type": "fake"}, "backup": {"type": "fake"}},
    "default_tier": "balanced",
    "tiers": {
        "fast": ["primary/p-small", "backup/b-small"],
        "balanced": ["primary/p-mid", "backup/b-large"],
        "best": ["primary/p-big", "primary/p-mid", "backup/b-large"],
    },
    "rules": [
        {"name": "legal-pinned", "when": {"team": "legal"}, "then": {"chain": ["primary/p-big"]}},
        {"name": "long-fast", "when": {"tier": "fast", "min_prompt_tokens": 500}, "then": {"tier": "balanced"}},
    ],
    "pricing": {
        "p-small": {"input_per_mtok": 1, "output_per_mtok": 5},
        "p-mid": {"input_per_mtok": 3, "output_per_mtok": 15},
        "p-big": {"input_per_mtok": 15, "output_per_mtok": 75},
        "b-small": {"input_per_mtok": 0.5, "output_per_mtok": 1.5},
        "b-large": {"input_per_mtok": 2, "output_per_mtok": 8},
    },
    "teams": {
        "alpha": {"keys": [hash_key(KEYS["alpha"])], "monthly_budget_usd": 100, "soft_limit_pct": 0.8},
        "beta": {"keys": [hash_key(KEYS["beta"])], "monthly_budget_usd": 100, "tiers": ["fast"]},
        "legal": {"keys": [hash_key(KEYS["legal"])], "monthly_budget_usd": 100},
    },
}


def config(**overrides):
    raw = copy.deepcopy(BASE_CONFIG)
    for path, value in overrides.items():
        node = raw
        parts = path.split("__")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    return parse_config(raw)


class Env:
    def __init__(self, cfg=None, ledger=None):
        self.clock = VirtualClock()
        self.primary = FakeProvider("primary", clock=self.clock, latency_s=0.5)
        self.backup = FakeProvider("backup", clock=self.clock, latency_s=0.8)
        self.gw = Gateway(
            cfg or config(),
            providers={"primary": self.primary, "backup": self.backup},
            clock=self.clock,
            ledger=ledger,
        )

    def chat(self, team="alpha", text="hello", **kw):
        cache_mode = kw.pop("cache_mode", "default")
        req = ChatRequest(messages=[{"role": "user", "content": text}], **kw)
        return asyncio.run(self.gw.chat(KEYS[team], req, cache_mode=cache_mode))


@pytest.fixture
def env():
    return Env()


def req(text="hello", **kw) -> ChatRequest:
    return ChatRequest(messages=[{"role": "user", "content": text}], **kw)
