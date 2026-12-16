"""Minimal Prometheus text-format metrics (no client library dependency)."""

from __future__ import annotations

import bisect
import math


def _fmt_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
    return "{" + inner + "}"


def _escape(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt_value(v: float) -> str:
    if math.isinf(v):
        return "+Inf"
    if float(v).is_integer():
        return str(int(v))
    return repr(float(v))


class _Metric:
    def __init__(self, name: str, help_text: str, mtype: str) -> None:
        self.name = name
        self.help = help_text
        self.type = mtype


class Counter(_Metric):
    def __init__(self, name: str, help_text: str) -> None:
        super().__init__(name, help_text, "counter")
        self.values: dict[tuple, float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(sorted(labels.items()))
        self.values[key] = self.values.get(key, 0.0) + amount

    def get(self, **labels: str) -> float:
        return self.values.get(tuple(sorted(labels.items())), 0.0)

    def render(self) -> list[str]:
        return [f"{self.name}{_fmt_labels(k)} {_fmt_value(v)}" for k, v in sorted(self.values.items())]


class Gauge(Counter):
    def __init__(self, name: str, help_text: str) -> None:
        _Metric.__init__(self, name, help_text, "gauge")
        self.values = {}

    def set(self, value: float, **labels: str) -> None:
        self.values[tuple(sorted(labels.items()))] = value


class Histogram(_Metric):
    def __init__(self, name: str, help_text: str, buckets: list[float]) -> None:
        super().__init__(name, help_text, "histogram")
        self.buckets = sorted(buckets)
        self.series: dict[tuple, list] = {}  # key -> [bucket_counts, sum, count]

    def observe(self, value: float, **labels: str) -> None:
        key = tuple(sorted(labels.items()))
        s = self.series.setdefault(key, [[0] * len(self.buckets), 0.0, 0])
        idx = bisect.bisect_left(self.buckets, value)
        for i in range(idx, len(self.buckets)):
            s[0][i] += 1
        s[1] += value
        s[2] += 1

    def render(self) -> list[str]:
        lines = []
        for key, (counts, total, n) in sorted(self.series.items()):
            for b, c in zip(self.buckets, counts):
                lines.append(f"{self.name}_bucket{_fmt_labels(key + (('le', _fmt_value(b)),))} {c}")
            lines.append(f"{self.name}_bucket{_fmt_labels(key + (('le', '+Inf'),))} {n}")
            lines.append(f"{self.name}_sum{_fmt_labels(key)} {_fmt_value(total)}")
            lines.append(f"{self.name}_count{_fmt_labels(key)} {n}")
        return lines


class Metrics:
    def __init__(self) -> None:
        self.requests = Counter("gateway_requests_total", "Requests handled, by outcome.")
        self.provider_errors = Counter("gateway_provider_errors_total", "Failed upstream attempts.")
        self.fallbacks = Counter("gateway_fallbacks_total", "Times a request moved to the next target.")
        self.breaker_skips = Counter("gateway_breaker_skips_total", "Targets skipped because a breaker was open.")
        self.retry_budget_denied = Counter(
            "gateway_retry_budget_denied_total", "Retries refused because the retry budget was empty."
        )
        self.tokens = Counter("gateway_tokens_total", "Tokens billed, by direction.")
        self.cost = Counter("gateway_cost_usd_total", "Estimated spend in USD (from configured prices).")
        self.saved = Counter("gateway_cache_saved_usd_total", "Estimated spend avoided by cache hits.")
        self.cache = Counter("gateway_cache_lookups_total", "Cache lookups by result.")
        self.budget_rejections = Counter("gateway_budget_rejections_total", "Requests refused by hard budget.")
        self.breaker_state = Gauge("gateway_breaker_state", "0 closed, 1 half-open, 2 open.")
        self.team_spend = Gauge("gateway_team_month_spend_usd", "Month-to-date spend per team.")
        self.latency = Histogram(
            "gateway_request_latency_seconds",
            "End-to-end request latency.",
            [0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60],
        )
        self.overhead = Histogram(
            "gateway_overhead_seconds",
            "Time spent in the gateway itself, excluding upstream calls.",
            [0.0001, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05],
        )

    def all(self) -> list[_Metric]:
        return [v for v in vars(self).values() if isinstance(v, _Metric)]

    def render(self) -> str:
        out: list[str] = []
        for m in self.all():
            out.append(f"# HELP {m.name} {m.help}")
            out.append(f"# TYPE {m.name} {m.type}")
            out.extend(m.render())
        return "\n".join(out) + "\n"
