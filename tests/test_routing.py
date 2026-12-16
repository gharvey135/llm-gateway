import copy

import pytest

from llm_gateway import GatewayError, parse_config
from llm_gateway.config import ConfigError

from .conftest import BASE_CONFIG


def test_default_tier_routes_to_primary_of_balanced(env):
    r = env.chat()
    assert (r.provider, r.model) == ("primary", "p-mid")
    assert r.headers["X-Gateway-Tier"] == "balanced"


def test_requested_tier_is_honoured(env):
    r = env.chat(tier="fast")
    assert r.model == "p-small"


def test_team_rule_pins_chain(env):
    r = env.chat(team="legal", tier="fast")
    assert r.model == "p-big"
    assert r.headers["X-Gateway-Route-Rule"] == "legal-pinned"


def test_long_prompt_leaves_fast_tier(env):
    r = env.chat(tier="fast", text="x" * 4000)  # ~1000 tokens
    assert r.model == "p-mid"
    assert r.headers["X-Gateway-Route-Rule"] == "long-fast"


def test_first_matching_rule_wins(env):
    # legal + long fast prompt: legal-pinned is listed first
    r = env.chat(team="legal", tier="fast", text="x" * 4000)
    assert r.model == "p-big"


def test_unknown_tier_is_400(env):
    with pytest.raises(GatewayError) as e:
        env.chat(tier="turbo")
    assert e.value.status == 400


def test_team_restricted_to_allowed_tiers(env):
    assert env.chat(team="beta", tier="fast").model == "p-small"
    with pytest.raises(GatewayError) as e:
        env.chat(team="beta", tier="best")
    assert e.value.status == 403 and e.value.error_type == "tier_not_allowed"


def test_unknown_key_is_401(env):
    import asyncio

    from .conftest import req

    with pytest.raises(GatewayError) as e:
        asyncio.run(env.gw.chat("gw-not-a-real-key", req()))
    assert e.value.status == 401


def _raw():
    return copy.deepcopy(BASE_CONFIG)


def test_config_rejects_plaintext_keys():
    raw = _raw()
    raw["teams"]["alpha"]["keys"] = ["gw-plaintext-key"]
    with pytest.raises(ConfigError, match="sha256"):
        parse_config(raw)


def test_config_rejects_unknown_provider_in_chain():
    raw = _raw()
    raw["tiers"]["fast"] = ["nowhere/model"]
    with pytest.raises(ConfigError, match="unknown provider"):
        parse_config(raw)


def test_config_rejects_rule_with_both_tier_and_chain():
    raw = _raw()
    raw["rules"] = [{"name": "bad", "when": {}, "then": {"tier": "fast", "chain": ["primary/x"]}}]
    with pytest.raises(ConfigError):
        parse_config(raw)


def test_config_rejects_shared_key_hash():
    raw = _raw()
    raw["teams"]["beta"]["keys"] = raw["teams"]["alpha"]["keys"]
    with pytest.raises(ConfigError, match="more than one team"):
        parse_config(raw)
