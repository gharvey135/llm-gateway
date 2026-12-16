from llm_gateway.cache import CachedResponse, ResponseCache
from llm_gateway.clock import VirtualClock

from .conftest import Env, config


def test_deterministic_request_is_served_from_cache(env):
    first = env.chat(text="What is our refund policy?", temperature=0)
    second = env.chat(text="What is our refund policy?", temperature=0)
    assert first.cache == "miss" and second.cache == "hit"
    assert second.text == first.text
    assert env.primary.calls == 1
    assert second.cost_usd == 0
    rec = env.gw.ledger.records[-1]
    assert rec.cache == "hit" and rec.saved_usd == first.cost_usd > 0


def test_whitespace_differences_still_hit(env):
    env.chat(text="  summarize this  ", temperature=0)
    assert env.chat(text="summarize this", temperature=0).cache == "hit"


def test_sampling_temperature_is_not_cached(env):
    env.chat(text="write a slogan", temperature=0.7)
    r = env.chat(text="write a slogan", temperature=0.7)
    assert r.cache == "ineligible" and env.primary.calls == 2


def test_default_temperature_is_not_cached(env):
    env.chat(text="hi")
    assert env.chat(text="hi").cache == "ineligible"


def test_force_caches_even_with_temperature(env):
    env.chat(text="slogan", temperature=0.9, cache_mode="force")
    assert env.chat(text="slogan", temperature=0.9, cache_mode="force").cache == "hit"


def test_bypass_header_skips_lookup_and_store(env):
    env.chat(text="q", temperature=0, cache_mode="bypass")
    assert env.chat(text="q", temperature=0, cache_mode="bypass").cache == "bypass"
    assert env.chat(text="q", temperature=0).cache == "miss"  # bypass did not store


def test_cache_is_isolated_per_team(env):
    env.chat(team="alpha", text="shared question", temperature=0, tier="fast")
    r = env.chat(team="beta", text="shared question", temperature=0, tier="fast")
    assert r.cache == "miss"


def test_different_tier_is_a_different_entry(env):
    env.chat(text="q", temperature=0, tier="fast")
    assert env.chat(text="q", temperature=0, tier="balanced").cache == "miss"


def test_ttl_expiry(env):
    env.chat(text="q", temperature=0)
    env.clock.advance(601)
    assert env.chat(text="q", temperature=0).cache == "miss"


def test_cache_disabled_in_config():
    env = Env(config(cache__enabled=False))
    env.chat(text="q", temperature=0)
    assert env.chat(text="q", temperature=0).cache == "ineligible"


def test_lru_eviction():
    c = ResponseCache(VirtualClock(), ttl_s=100, max_entries=2)
    entry = CachedResponse("t", "p", "m", 1, 1, 0.0, VirtualClock().time())
    c.put("a", entry)
    c.put("b", entry)
    c.get("a")
    c.put("c", entry)
    assert c.get("b") is None and c.get("a") is not None and len(c) == 2


def test_failed_request_is_not_cached(env):
    env.primary.mode = env.backup.mode = "down"
    try:
        env.chat(text="q", temperature=0)
    except Exception:
        pass
    env.primary.mode = env.backup.mode = "ok"
    assert env.chat(text="q", temperature=0).cache == "miss"
