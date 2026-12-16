"""Clocks. The gateway never calls time.time() directly so tests and the
simulation can run against a virtual clock."""

from __future__ import annotations

import asyncio
import time


class SystemClock:
    def time(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class VirtualClock:
    """A clock that only moves when told to. sleep() advances it instantly."""

    def __init__(self, start: float = 1_796_083_200.0) -> None:  # 2026-12-01T00:00:00Z
        self._now = start

    def time(self) -> float:
        return self._now

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def set(self, now: float) -> None:
        """Move to `now`, forwards or backwards. The traffic simulation uses this
        to start every request at its own arrival time."""
        self._now = now

    async def sleep(self, seconds: float) -> None:
        self._now += seconds
        await asyncio.sleep(0)
