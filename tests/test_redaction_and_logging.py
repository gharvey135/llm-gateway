import json
import logging

from llm_gateway.redact import redact

from .conftest import Env, config


# Fake key built at runtime so secret scanners do not flag the fixture.
FAKE_PROVIDER_KEY = "sk-" + "ant-" + "abcdefghijklmnop1234"


def test_redacts_common_pii_and_secrets():
    text = (
        "Contact jane.doe@example.com or +1 415-555-0134. SSN 123-45-6789. "
        f"Card 4111 1111 1111 1111. Key {FAKE_PROVIDER_KEY} and gw-AbCdEfGhIjKlMnOp. "
        "Host 10.0.0.12. Authorization: Bearer abcdefghijklmnopqrstuvwxyz"
    )
    out = redact(text)
    for secret in ["jane.doe@example.com", "415-555-0134", "123-45-6789", "4111 1111 1111 1111",
                   FAKE_PROVIDER_KEY, "gw-AbCdEfGhIjKlMnOp", "10.0.0.12", "abcdefghijklmnopqrstuvwxyz"]:
        assert secret not in out, secret
    assert "[REDACTED_EMAIL]" in out and "[REDACTED_CARD]" in out


def test_non_luhn_digit_runs_are_kept():
    assert redact("order 1234567890123") == "order 1234567890123"


def _request_logs(caplog):
    return [json.loads(r.message) for r in caplog.records if r.name == "llm_gateway" and '"event": "request"' in r.message]


def test_prompts_are_not_logged_by_default(caplog):
    caplog.set_level(logging.INFO, logger="llm_gateway")
    env = Env()
    env.chat(text="customer jane@example.com wants a refund")
    logs = _request_logs(caplog)
    assert logs and "prompt" not in logs[-1]
    assert "jane@example.com" not in caplog.text


def test_prompt_logging_opt_in_is_redacted(caplog):
    caplog.set_level(logging.INFO, logger="llm_gateway")
    env = Env(config(server__log_prompts=True))
    env.chat(text="customer jane@example.com wants a refund")
    entry = _request_logs(caplog)[-1]
    assert "[REDACTED_EMAIL]" in entry["prompt"]
    assert "jane@example.com" not in caplog.text
