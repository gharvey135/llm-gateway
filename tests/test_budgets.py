import pytest

from llm_gateway import GatewayError
from llm_gateway.accounting import UsageLedger

from .conftest import Env, config


def _spend_until(env, state, team="alpha"):
    for i in range(10_000):
        if env.gw.budgets.status(team).state == state:
            return i
        env.chat(team=team, text=f"q{i} " + "x" * 400)
    raise AssertionError("never reached " + state)


def test_soft_limit_adds_warning_header():
    env = Env(config(teams__alpha__monthly_budget_usd=0.02))
    _spend_until(env, "soft")
    r = env.chat(text="one more")
    assert "X-Gateway-Budget-Warning" in r.headers
    assert "alpha" in r.headers["X-Gateway-Budget-Warning"]


def test_no_warning_below_soft_limit(env):
    assert "X-Gateway-Budget-Warning" not in env.chat().headers


def test_hard_limit_rejects_with_clear_429():
    env = Env(config(teams__alpha__monthly_budget_usd=0.02))
    _spend_until(env, "hard")
    calls = env.primary.calls
    with pytest.raises(GatewayError) as e:
        env.chat(text="blocked")
    err = e.value
    assert err.status == 429 and err.error_type == "budget_exceeded"
    assert "monthly LLM budget" in err.message and "2027-01-01" in err.message
    assert int(err.headers["Retry-After"]) > 0
    assert env.primary.calls == calls  # nothing sent upstream
    assert env.gw.ledger.records[-1].error_type == "budget_exceeded"


def test_hard_limit_does_not_affect_other_teams():
    env = Env(config(teams__alpha__monthly_budget_usd=0.02))
    _spend_until(env, "hard")
    assert env.chat(team="legal").provider == "primary"


def test_overshoot_is_bounded_by_one_request():
    env = Env(config(teams__alpha__monthly_budget_usd=0.02))
    _spend_until(env, "hard")
    spent = env.gw.budgets.status("alpha").spent_usd
    max_single = max(r.cost_usd for r in env.gw.ledger.records)
    assert spent - 0.02 <= max_single


def test_budget_resets_next_month():
    env = Env(config(teams__alpha__monthly_budget_usd=0.02))
    _spend_until(env, "hard")
    env.clock.advance(31 * 86400)
    assert env.chat(text="new month").provider == "primary"


def test_zero_budget_means_unlimited():
    env = Env(config(teams__alpha__monthly_budget_usd=0))
    for i in range(20):
        env.chat(text=f"q{i}" + "x" * 2000)
    assert env.gw.budgets.status("alpha").state == "ok"


def test_spend_survives_restart(tmp_path):
    path = tmp_path / "usage.jsonl"
    cfg = config(teams__alpha__monthly_budget_usd=0.02)
    env = Env(cfg, ledger=UsageLedger(str(path)))
    _spend_until(env, "hard")
    restarted = Env(cfg, ledger=UsageLedger(str(path)))
    with pytest.raises(GatewayError) as e:
        restarted.chat(text="after restart")
    assert e.value.status == 429
