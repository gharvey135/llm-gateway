"""Exact-match response cache.

Only identical requests hit: same team, same routed primary target, same
system prompt, messages, max_tokens and temperature. Keys are scoped per team
so one team can never be served another team's response."""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass


@dataclass
class CachedResponse:
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    stored_at: float


def normalize_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        content = m.get("content", "")
        if isinstance(content, str):
            content = content.strip()
        out.append({"role": m.get("role"), "content": content})
    return out


def cache_key(
    team: str,
    primary_target: str,
    system: str | None,
    messages: list[dict],
    max_tokens: int,
    temperature: float | None,
) -> str:
    canonical = json.dumps(
        {
            "team": team,
            "target": primary_target,
            "system": (system or "").strip(),
            "messages": normalize_messages(messages),
            "max_tokens": max_tokens,
            "temperature": temperature,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class ResponseCache:
    def __init__(self, clock, ttl_s: float = 3600.0, max_entries: int = 10_000) -> None:
        self.clock = clock
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self._data: OrderedDict[str, CachedResponse] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> CachedResponse | None:
        entry = self._data.get(key)
        if entry is None:
            self.misses += 1
            return None
        if self.clock.time() - entry.stored_at > self.ttl_s:
            del self._data[key]
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return entry

    def put(self, key: str, value: CachedResponse) -> None:
        self._data[key] = value
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    def __len__(self) -> int:
        return len(self._data)
