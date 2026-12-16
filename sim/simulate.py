"""Replays sim/traffic.jsonl through the real Gateway against fake providers
with scripted outages, then prints the results table used in the README.

Runs on a virtual clock: provider latency and outages are simulated, so the
1,000-request replay takes about a second. Each request starts on the clock at
its own arrival time (so overlapping requests see the faults they would see in
production), but requests are processed one after another, so breaker, cache
and budget state changes apply in arrival order. Gateway overhead is measured
on the real wall clock.

    python sim/simulate.py [--traffic sim/traffic.jsonl] [--scenario sim/scenario.yaml] [--json out.json]
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from llm_gateway import ChatRequest, Gateway, GatewayError, parse_config  # noqa: E402
from llm_gateway.clock import VirtualClock  # noqa: E402
from llm_gateway.providers import FakeProvider, FaultWindow  # noqa: E402
from llm_gateway.report import percentile, render, summarize  # noqa: E402

DEMO_KEYS = {
    "search": "gw-demo-search-key-0001",
    "support": "gw-demo-support-key-0002",
    "legal": "gw-demo-legal-key-0003",
    "growth": "gw-demo-growth-key-0004",
}


def deep_merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in extra.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def build(scenario: dict, clock: VirtualClock, epoch: float):
    raw = yaml.safe_load((ROOT / scenario["base_config"]).read_text())
    raw = deep_merge(raw, scenario.get("overrides", {}))
    raw["server"]["usage_log"] = None
    cfg = parse_config(raw)
    providers = {}
    for name, opts in scenario["providers"].items():
        faults = [
            FaultWindow(epoch + f["start"], epoch + f["end"], f["mode"], f.get("latency_s", 60.0))
            for f in scenario["faults"]
            if f["provider"] == name
        ]
        providers[name] = FakeProvider(
            name,
            clock=clock,
            model_latency_s=opts.get("model_latency_s"),
            per_output_token_s=opts.get("per_output_token_s", 0.0),
            faults=faults,
            stream_cut_every=opts.get("stream_cut_every", 0),
        )
    return Gateway(cfg, providers=providers, clock=clock), providers


def expand(row: dict) -> str:
    return row["prompt"] + row.get("pad_text", "") * row.get("pad_times", 0)


async def replay(gw: Gateway, clock: VirtualClock, epoch: float, rows: list[dict]) -> list[dict]:
    outcomes = []
    for row in rows:
        clock.set(epoch + row["t"])
        req = ChatRequest(
            messages=[{"role": "user", "content": expand(row)}],
            tier=row["tier"],
            temperature=row["temperature"],
            max_tokens=row["max_tokens"],
            stream=row["stream"],
        )
        key = DEMO_KEYS[row["team"]]
        try:
            if row["stream"]:
                handle = await gw.chat_stream(key, req, request_id=row["id"])
                async for _ in handle.events:
                    pass
            else:
                await gw.chat(key, req, request_id=row["id"])
            outcomes.append({"id": row["id"]})
        except GatewayError as e:
            outcomes.append({"id": row["id"], "error": e.error_type})
    return outcomes


def primary_would_fail(gw: Gateway, providers: dict, rec, epoch: float, row: dict) -> bool:
    """Counterfactual: the team calls its primary model directly, no gateway."""
    chain = gw.router.route(rec.team, row["tier"], len(expand(row)) // 4).chain
    p = providers[chain[0].provider]
    t = epoch + row["t"]
    for w in p.faults:
        if w.start <= t < w.end:
            return True
    if row["stream"] and p.stream_cut_every:
        from llm_gateway.providers.fake import _h

        return _h(row["id"]) % p.stream_cut_every == 0
    return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--traffic", default=str(ROOT / "sim" / "traffic.jsonl"))
    ap.add_argument("--scenario", default=str(ROOT / "sim" / "scenario.yaml"))
    ap.add_argument("--json", help="also write the metrics to this file")
    args = ap.parse_args(argv)

    logging.getLogger("llm_gateway").setLevel(logging.WARNING)
    scenario = yaml.safe_load(Path(args.scenario).read_text())
    rows = [json.loads(line) for line in Path(args.traffic).read_text().splitlines() if line.strip()]
    clock = VirtualClock()
    epoch = clock.time()
    gw, providers = build(scenario, clock, epoch)
    asyncio.run(replay(gw, clock, epoch, rows))

    records = gw.ledger.records
    assert len(records) == len(rows), "every request must produce exactly one ledger record"
    by_id = {r["id"]: r for r in rows}
    dicts = [json.loads(r.to_json()) for r in records]
    summary = summarize(dicts)

    # ---- availability (budget rejections are correct behaviour, not outages)
    def window_of(t: float) -> str:
        for f in reversed(scenario["faults"]):  # later (narrower) windows win where they overlap
            if f["start"] <= t < f["end"]:
                return f["name"]
        return "no fault"

    served = [r for r in records if r.error_type != "budget_exceeded"]
    win_stats: dict[str, dict] = {}
    for r in served:
        row = by_id[r.request_id]
        w = window_of(row["t"])
        s = win_stats.setdefault(w, {"n": 0, "ok": 0, "direct_ok": 0})
        s["n"] += 1
        s["ok"] += r.status == 200
        s["direct_ok"] += not primary_would_fail(gw, providers, r, epoch, row)
    total_n = sum(s["n"] for s in win_stats.values())
    total_ok = sum(s["ok"] for s in win_stats.values())
    total_direct = sum(s["direct_ok"] for s in win_stats.values())

    # ---- budget enforcement correctness: replay spend in order and compare
    budget_check = {}
    for team, tcfg in gw.cfg.teams.items():
        spent, wrong_reject, wrong_admit, soft_wrong, rejected = 0.0, 0, 0, 0, 0
        for r in records:
            if r.team != team:
                continue
            should_block = tcfg.monthly_budget_usd > 0 and spent >= tcfg.monthly_budget_usd
            should_warn = (
                tcfg.monthly_budget_usd > 0 and not should_block and spent >= tcfg.monthly_budget_usd * tcfg.soft_limit_pct
            )
            blocked = r.error_type == "budget_exceeded"
            rejected += blocked
            wrong_reject += blocked and not should_block
            wrong_admit += (not blocked) and should_block
            soft_wrong += (r.budget_state == "soft") != should_warn and not blocked
            spent += r.cost_usd
        budget_check[team] = {
            "budget_usd": tcfg.monthly_budget_usd,
            "spent_usd": spent,
            "overshoot_usd": max(0.0, spent - tcfg.monthly_budget_usd) if tcfg.monthly_budget_usd else 0.0,
            "rejected": rejected,
            "wrong_rejections": wrong_reject,
            "wrong_admissions": wrong_admit,
            "wrong_soft_warnings": soft_wrong,
        }

    cost, saved = summary["cost_usd"], summary["saved_usd"]
    streams = [r for r in records if r.stream and r.error_type != "budget_exceeded"]
    cut = [r for r in streams if r.error_type == "stream_interrupted"]
    upstream = [r for r in records if r.status == 200 and r.cache != "hit"]
    outage_lat = [r.latency_ms for r in upstream if window_of(by_id[r.request_id]["t"]) != "no fault"]
    normal_lat = [r.latency_ms for r in upstream if window_of(by_id[r.request_id]["t"]) == "no fault"]
    failed = [r for r in served if r.status != 200]
    fail_detail: dict[tuple, int] = {}
    for r in failed:
        k = (window_of(by_id[r.request_id]["t"]), r.team, r.error_type)
        fail_detail[k] = fail_detail.get(k, 0) + 1

    print("=" * 78)
    print(f"Replayed {len(rows)} requests over {rows[-1]['t']:.0f} simulated seconds")
    print("=" * 78)
    print("\nAvailability (excluding correct budget rejections)")
    print(f"  {'window':<44}{'requests':>9}{'gateway':>10}{'direct':>10}")
    for name in ["no fault"] + [f["name"] for f in scenario["faults"]]:
        s = win_stats.get(name)
        if s:
            print(f"  {name:<44}{s['n']:>9}{s['ok'] / s['n']:>10.1%}{s['direct_ok'] / s['n']:>10.1%}")
    print(f"  {'overall':<44}{total_n:>9}{total_ok / total_n:>10.1%}{total_direct / total_n:>10.1%}")
    print("  (direct = same request sent straight to its primary model with no fallback)")
    print("  Failed requests (window / team / error):")
    for (w, team, et), n in sorted(fail_detail.items()):
        print(f"    {w:<44}{team:<9}{et:<22}{n:>4}")
    print(f"  Streams interrupted mid-response: {len(cut)} of {len(streams)}")
    print(f"  Breaker trips: " + ", ".join(f"{n}={b.times_opened}" for n, b in gw.breakers.items()))
    print(f"  Retries refused by retry budget: {gw.retry_budget.denied}")

    print("\nCache")
    print(f"  Hit rate: {summary['cache_hit_rate_eligible']:.1%} of cacheable (temperature 0) requests, "
          f"{summary['cache_hit_rate_all']:.1%} of all successful requests")
    print(f"  Estimated spend: ${cost:.4f}; avoided by cache: ${saved:.4f} "
          f"({saved / (cost + saved):.1%} of what the same traffic would cost with no cache)")

    print("\nBudget enforcement (replayed against the ledger in order)")
    print(f"  {'team':<10}{'budget $':>10}{'spent $':>10}{'overshoot $':>13}{'429s':>6}{'wrong 429':>11}{'missed 429':>12}{'wrong warn':>12}")
    for team, b in budget_check.items():
        print(f"  {team:<10}{b['budget_usd']:>10.2f}{b['spent_usd']:>10.4f}{b['overshoot_usd']:>13.4f}"
              f"{b['rejected']:>6}{b['wrong_rejections']:>11}{b['wrong_admissions']:>12}{b['wrong_soft_warnings']:>12}")

    print("\nLatency")
    print(f"  Upstream-served p50/p95 (simulated provider time + gateway): no-fault {percentile(normal_lat, 50):.0f} / "
          f"{percentile(normal_lat, 95):.0f} ms; during faults {percentile(outage_lat, 50):.0f} / {percentile(outage_lat, 95):.0f} ms "
          f"(p99 {percentile(outage_lat, 99):.0f} ms, max {max(outage_lat, default=0):.0f} ms)")
    print(f"  Gateway overhead p50/p95 (real wall clock): {summary['overhead_p50_ms']:.3f} / {summary['overhead_p95_ms']:.3f} ms")
    print(f"  Fallback rate: {summary['fallback_rate']:.1%} of upstream-served requests")

    print("\nUsage report (same output as `llm-gateway report`)")
    print("-" * 78)
    print(render(summary))

    if args.json:
        Path(args.json).write_text(json.dumps({
            "summary": summary,
            "availability": win_stats,
            "budget": budget_check,
            "streams": {"total": len(streams), "interrupted": len(cut)},
            "failures": [{"window": w, "team": t, "error": e, "count": n} for (w, t, e), n in sorted(fail_detail.items())],
            "breaker_trips": {n: b.times_opened for n, b in gw.breakers.items()},
            "retry_budget_denied": gw.retry_budget.denied,
        }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
