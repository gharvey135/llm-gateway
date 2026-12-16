import json

from llm_gateway.accounting import Pricing, UsageLedger, estimate_tokens, month_key, next_month_start
from llm_gateway.config import Price
from llm_gateway.report import percentile, render, summarize


def test_cost_formula_uses_configured_prices():
    p = Pricing({"m": Price(3.0, 15.0)})
    assert p.cost("m", 1_000_000, 0) == 3.0
    assert p.cost("m", 2000, 1000) == (2000 * 3 + 1000 * 15) / 1e6


def test_unknown_model_costs_zero_but_is_flagged():
    p = Pricing({})
    assert p.cost("mystery", 100, 100) == 0.0 and not p.known("mystery")


def test_response_cost_matches_tokens(env):
    r = env.chat(tier="fast")
    assert r.cost_usd == (r.input_tokens * 1 + r.output_tokens * 5) / 1e6


def test_ledger_never_contains_prompt_text(tmp_path, env):
    path = tmp_path / "u.jsonl"
    env.gw.ledger = UsageLedger(str(path))
    env.gw.budgets.ledger = env.gw.ledger
    env.chat(text="my email is jane@example.com and the secret plan is X")
    content = path.read_text()
    assert "jane@example.com" not in content and "secret plan" not in content
    rec = json.loads(content.splitlines()[0])
    assert rec["team"] == "alpha" and rec["input_tokens"] > 0


def test_month_helpers():
    ts = 1_796_083_200.0  # 2026-12-01
    assert month_key(ts) == "2026-12"
    assert next_month_start(ts) == "2027-01-01"


def test_estimate_tokens():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd" * 10) == 10


def test_percentile_interpolates():
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([], 95) == 0.0


def test_report_summarizes_cost_cache_and_fallbacks(env):
    env.chat(text="a", temperature=0)
    env.chat(text="a", temperature=0)
    env.primary.mode = "down"
    env.chat(text="b")
    records = [json.loads(r.to_json()) for r in env.gw.ledger.records]
    s = summarize(records)
    assert s["requests"] == 3 and s["ok"] == 3
    assert s["cache_hit_rate_eligible"] == 0.5
    assert s["fallback_rate"] == 0.5  # 1 of 2 upstream-served requests
    assert s["saved_usd"] > 0
    text = render(s)
    assert "alpha" in text and "backup/b-large" in text
