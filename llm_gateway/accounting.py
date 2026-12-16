"""Token and cost accounting, the usage ledger, and per-team monthly budgets."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Price, TeamConfig


def estimate_tokens(text: str) -> int:
    """Rough token estimate (about 4 characters per token). Used for routing
    by prompt length and when a stream ends without a usage report."""
    return max(1, (len(text) + 3) // 4) if text else 0


class Pricing:
    """Prices come from config. The shipped values are placeholders: set them
    to your negotiated rates before trusting any cost figure."""

    def __init__(self, table: dict[str, Price]) -> None:
        self.table = table

    def known(self, model: str) -> bool:
        return model in self.table

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        price = self.table.get(model)
        if price is None:
            return 0.0
        return (input_tokens * price.input_per_mtok + output_tokens * price.output_per_mtok) / 1_000_000


@dataclass
class UsageRecord:
    ts: float
    request_id: str
    team: str
    tier: str
    route_rule: str | None
    provider: str | None
    model: str | None
    status: int
    error_type: str | None
    cache: str  # hit | miss | bypass | ineligible
    stream: bool
    input_tokens: int
    output_tokens: int
    tokens_estimated: bool
    cost_usd: float
    saved_usd: float
    attempts: int
    fallbacks: int
    latency_ms: float
    overhead_ms: float
    budget_state: str  # ok | soft | hard

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))


def month_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")


def next_month_start(ts: float) -> str:
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return f"{year:04d}-{month:02d}-01"


class UsageLedger:
    """Append-only usage records. Kept in memory and, if a path is given,
    appended to a JSONL file that is replayed on startup so budgets survive a
    restart. Records hold counts and costs only, never prompt or response text."""

    def __init__(self, path: str | None = None) -> None:
        self.path = Path(path) if path else None
        self.records: list[UsageRecord] = []
        self._spend: dict[tuple[str, str], float] = {}
        if self.path and self.path.exists():
            for line in self.path.read_text().splitlines():
                if line.strip():
                    self._index(UsageRecord(**json.loads(line)))
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def _index(self, rec: UsageRecord) -> None:
        self.records.append(rec)
        key = (rec.team, month_key(rec.ts))
        self._spend[key] = self._spend.get(key, 0.0) + rec.cost_usd

    def record(self, rec: UsageRecord) -> None:
        self._index(rec)
        if self.path:
            with self.path.open("a") as fh:
                fh.write(rec.to_json() + "\n")

    def month_spend(self, team: str, ts: float) -> float:
        return self._spend.get((team, month_key(ts)), 0.0)


@dataclass
class BudgetStatus:
    state: str  # ok | soft | hard
    spent_usd: float
    budget_usd: float
    soft_limit_usd: float
    resets_on: str


class BudgetManager:
    def __init__(self, teams: dict[str, TeamConfig], ledger: UsageLedger, clock) -> None:
        self.teams = teams
        self.ledger = ledger
        self.clock = clock

    def status(self, team: str) -> BudgetStatus:
        cfg = self.teams[team]
        now = self.clock.time()
        spent = self.ledger.month_spend(team, now)
        budget = cfg.monthly_budget_usd
        soft = budget * cfg.soft_limit_pct
        if budget > 0 and spent >= budget:
            state = "hard"
        elif budget > 0 and spent >= soft:
            state = "soft"
        else:
            state = "ok"
        return BudgetStatus(state, spent, budget, soft, next_month_start(now))
