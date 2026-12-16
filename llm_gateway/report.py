"""Usage report over the JSONL ledger: cost by team and model, cache hit rate,
fallback rate, latency percentiles."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * pct / 100
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def load_records(path: str | Path, month: str | None = None) -> list[dict]:
    from .accounting import month_key

    out = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if month and month_key(rec["ts"]) != month:
            continue
        out.append(rec)
    return out


def summarize(records: list[dict]) -> dict:
    ok = [r for r in records if r["status"] == 200]
    eligible = [r for r in records if r["cache"] in ("hit", "miss")]
    hits = [r for r in eligible if r["cache"] == "hit"]
    upstream_ok = [r for r in ok if r["cache"] != "hit"]
    by_team: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    by_model: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    errors: dict[str, int] = defaultdict(int)
    for r in records:
        t = by_team[r["team"]]
        t["requests"] += 1
        t["ok"] += r["status"] == 200
        t["cost_usd"] += r["cost_usd"]
        t["saved_usd"] += r["saved_usd"]
        t["budget_rejected"] += r["error_type"] == "budget_exceeded"
        if r["model"] and r["cache"] != "hit":
            m = by_model[f'{r["provider"]}/{r["model"]}']
            m["requests"] += 1
            m["input_tokens"] += r["input_tokens"]
            m["output_tokens"] += r["output_tokens"]
            m["cost_usd"] += r["cost_usd"]
        if r["status"] != 200:
            errors[f'{r["status"]} {r["error_type"]}'] += 1
    lat = [r["latency_ms"] for r in upstream_ok]  # cache hits are excluded: they never leave the gateway
    ovh = [r["overhead_ms"] for r in records]
    cost = sum(r["cost_usd"] for r in records)
    saved = sum(r["saved_usd"] for r in records)
    return {
        "requests": len(records),
        "ok": len(ok),
        "cost_usd": cost,
        "saved_usd": saved,
        "cache_hit_rate_eligible": len(hits) / len(eligible) if eligible else 0.0,
        "cache_hit_rate_all": len(hits) / len(ok) if ok else 0.0,
        "fallback_rate": sum(1 for r in upstream_ok if r["fallbacks"] > 0) / len(upstream_ok) if upstream_ok else 0.0,
        "latency_p50_ms": percentile(lat, 50),
        "latency_p95_ms": percentile(lat, 95),
        "overhead_p50_ms": percentile(ovh, 50),
        "overhead_p95_ms": percentile(ovh, 95),
        "by_team": {k: dict(v) for k, v in sorted(by_team.items())},
        "by_model": {k: dict(v) for k, v in sorted(by_model.items())},
        "errors": dict(sorted(errors.items())),
    }


def render(summary: dict) -> str:
    lines = []
    lines.append(f"Requests: {summary['requests']}   OK: {summary['ok']}")
    lines.append(f"Estimated cost: ${summary['cost_usd']:.4f}   Saved by cache: ${summary['saved_usd']:.4f}")
    lines.append(
        f"Cache hit rate: {summary['cache_hit_rate_eligible']:.1%} of cacheable requests, "
        f"{summary['cache_hit_rate_all']:.1%} of successful requests"
    )
    lines.append(f"Fallback rate: {summary['fallback_rate']:.1%} of upstream-served requests")
    lines.append(
        f"Upstream-served latency p50/p95: {summary['latency_p50_ms']:.0f} / {summary['latency_p95_ms']:.0f} ms   "
        f"Gateway overhead p50/p95: {summary['overhead_p50_ms']:.3f} / {summary['overhead_p95_ms']:.3f} ms"
    )
    lines.append("")
    lines.append(f"{'team':<12}{'requests':>9}{'ok':>7}{'cost $':>11}{'saved $':>10}{'budget 429':>12}")
    for team, t in summary["by_team"].items():
        lines.append(
            f"{team:<12}{int(t['requests']):>9}{int(t['ok']):>7}{t['cost_usd']:>11.4f}"
            f"{t['saved_usd']:>10.4f}{int(t['budget_rejected']):>12}"
        )
    lines.append("")
    lines.append(f"{'provider/model':<34}{'requests':>9}{'in tok':>10}{'out tok':>10}{'cost $':>11}")
    for model, m in summary["by_model"].items():
        lines.append(
            f"{model:<34}{int(m['requests']):>9}{int(m['input_tokens']):>10}"
            f"{int(m['output_tokens']):>10}{m['cost_usd']:>11.4f}"
        )
    if summary["errors"]:
        lines.append("")
        lines.append("Errors:")
        for k, v in summary["errors"].items():
            lines.append(f"  {k}: {v}")
    return "\n".join(lines)
