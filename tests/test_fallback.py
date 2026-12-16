import asyncio

import pytest

from llm_gateway import Gateway, GatewayError
from llm_gateway.clock import SystemClock
from llm_gateway.providers import FakeProvider

from .conftest import KEYS, Env, config, req


@pytest.mark.parametrize("mode", ["down", "rate_limited", "slow"])
def test_retryable_failure_falls_back_to_next_target(env, mode):
    env.primary.mode = mode
    r = env.chat()
    assert (r.provider, r.model) == ("backup", "b-large")
    assert r.headers["X-Gateway-Fallback-Position"] == "1"
    rec = env.gw.ledger.records[-1]
    assert rec.attempts == 2 and rec.fallbacks == 1 and rec.status == 200


def test_non_retryable_error_is_not_retried(env):
    env.primary.mode = "bad_request"
    with pytest.raises(GatewayError) as e:
        env.chat()
    assert e.value.status == 400 and e.value.error_type == "upstream_rejected"
    assert env.backup.calls == 0


def test_all_targets_down_is_503_with_retry_after(env):
    env.primary.mode = env.backup.mode = "down"
    with pytest.raises(GatewayError) as e:
        env.chat()
    assert e.value.status == 503
    assert "Retry-After" in e.value.headers
    assert env.gw.ledger.records[-1].error_type == "upstream_unavailable"


def test_max_attempts_caps_chain_walk():
    env = Env(config(server__max_attempts=2))
    env.primary.mode = env.backup.mode = "down"
    with pytest.raises(GatewayError):
        env.chat(tier="best")  # chain has 3 targets
    assert env.gw.ledger.records[-1].attempts == 2


def test_retry_budget_stops_retry_storm():
    env = Env(config(server__retry_budget_capacity=2, server__retry_budget_ratio=0.0, breaker__failure_threshold=100))
    env.primary.mode = "down"
    served_by_backup = 0
    for i in range(5):
        try:
            env.chat(text=f"q{i}")
            served_by_backup += 1
        except GatewayError as e:
            assert e.status == 503
    assert served_by_backup == 2  # only two retries were affordable
    assert env.gw.retry_budget.denied == 3


def test_real_timeout_triggers_fallback():
    """Uses the real clock: a provider that genuinely hangs is cut off by the timeout."""

    class Hanging(FakeProvider):
        async def complete(self, r, timeout_s):
            self.calls += 1
            await asyncio.sleep(5)

    cfg = config(server__request_timeout_s=0.05)
    clock = SystemClock()
    hang = Hanging("primary", clock=clock)
    gw = Gateway(cfg, providers={"primary": hang, "backup": FakeProvider("backup", clock=clock)}, clock=clock)
    r = asyncio.run(gw.chat(KEYS["alpha"], req()))
    assert r.provider == "backup"
    assert gw.metrics.provider_errors.get(provider="primary", kind="timeout") == 1


def test_disabled_provider_is_skipped():
    env = Env()
    del env.gw.providers["primary"]
    r = env.chat()
    assert r.provider == "backup"


def test_missing_credentials_disable_provider_not_crash():
    cfg = config(providers={"primary": {"type": "anthropic", "api_key_env": "NOPE_KEY"}, "backup": {"type": "fake"}})
    gw = Gateway(cfg, env={})
    assert "primary" in gw.disabled_providers
    r = asyncio.run(gw.chat(KEYS["alpha"], req()))
    assert r.provider == "backup"
