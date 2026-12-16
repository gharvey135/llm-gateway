from llm_gateway.clock import VirtualClock
from llm_gateway.resilience import CLOSED, HALF_OPEN, OPEN, CircuitBreaker, RetryBudget


def test_breaker_opens_after_threshold_and_skips_calls(env):
    env.primary.mode = "down"
    for i in range(3):
        env.chat(text=f"q{i}")
    assert env.gw.breakers["primary"].state == OPEN
    calls = env.primary.calls
    r = env.chat(text="after-open")
    assert r.provider == "backup"
    assert env.primary.calls == calls  # skipped without an upstream call
    assert env.gw.ledger.records[-1].attempts == 1


def test_breaker_half_opens_after_cooldown_and_closes_on_success(env):
    env.primary.mode = "down"
    for i in range(3):
        env.chat(text=f"q{i}")
    env.primary.mode = "ok"
    env.clock.advance(31)
    assert env.gw.breakers["primary"].state == HALF_OPEN
    r = env.chat(text="probe")
    assert r.provider == "primary"
    assert env.gw.breakers["primary"].state == CLOSED


def test_failed_probe_reopens_for_another_cooldown(env):
    env.primary.mode = "down"
    for i in range(3):
        env.chat(text=f"q{i}")
    env.clock.advance(31)
    env.chat(text="probe")  # probe fails, served by backup
    b = env.gw.breakers["primary"]
    assert b.state == OPEN and b.times_opened == 2


def test_only_one_probe_in_half_open():
    clock = VirtualClock()
    b = CircuitBreaker("p", clock, failure_threshold=1, cooldown_s=10)
    b.record_failure()
    clock.advance(10)
    assert b.allow() is True
    assert b.allow() is False  # second caller waits for the probe verdict
    b.record_success()
    assert b.allow() is True


def test_success_resets_consecutive_failures():
    b = CircuitBreaker("p", VirtualClock(), failure_threshold=3)
    b.record_failure()
    b.record_failure()
    b.record_success()
    b.record_failure()
    b.record_failure()
    assert b.state == CLOSED


def test_retry_budget_refills_from_traffic():
    rb = RetryBudget(ratio=0.5, capacity=1)
    assert rb.try_spend()
    assert not rb.try_spend()
    rb.deposit()
    rb.deposit()
    assert rb.try_spend()
