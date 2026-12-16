import json

import pytest
from fastapi.testclient import TestClient

from llm_gateway.app import create_app
from llm_gateway.providers import FakeProvider

from .conftest import KEYS, Env


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def stream(env, text="tell me a story", team="alpha", rid=None):
    client = TestClient(create_app(env.gw))
    headers = {"Authorization": f"Bearer {KEYS[team]}"}
    if rid:
        headers["X-Request-Id"] = rid
    body = {"messages": [{"role": "user", "content": text}], "stream": True}
    return client.post("/v1/chat", json=body, headers=headers)


def test_stream_relays_deltas_and_accounts_usage_at_end(env):
    resp = stream(env)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    kinds = [e for e, _ in events]
    assert kinds[0] == "start" and kinds[-1] == "done" and "delta" in kinds
    done = events[-1][1]
    assert done["complete"] is True and done["usage"]["estimated"] is False
    rec = env.gw.ledger.records[-1]
    assert rec.stream and rec.status == 200
    assert rec.output_tokens == done["usage"]["output_tokens"] > 0
    assert rec.cost_usd > 0
    text = "".join(d["text"] for e, d in events if e == "delta")
    assert text.startswith("[primary/p-mid]")


def test_stream_falls_back_before_first_token(env):
    env.primary.mode = "down"
    resp = stream(env)
    assert resp.status_code == 200
    assert resp.headers["X-Gateway-Provider"] == "backup"
    assert parse_sse(resp.text)[0][1]["provider"] == "backup"


def test_stream_all_down_returns_json_503(env):
    env.primary.mode = env.backup.mode = "down"
    resp = stream(env)
    assert resp.status_code == 503
    assert resp.json()["error"]["type"] == "upstream_unavailable"


def test_mid_stream_failure_is_reported_not_hidden():
    env = Env()
    env.primary.stream_cut_every = 1  # every stream is cut halfway
    env.primary.report_stream_usage = False
    resp = stream(env, rid="cut-me")
    events = parse_sse(resp.text)
    kinds = [e for e, _ in events]
    assert "delta" in kinds and "error" in kinds
    assert events[-1][1]["complete"] is False
    rec = env.gw.ledger.records[-1]
    assert rec.status == 502 and rec.error_type == "stream_interrupted"
    assert rec.tokens_estimated and rec.output_tokens > 0  # partial output is still billed
    assert env.backup.calls == 0  # no silent switch mid-answer


def test_stream_without_usage_report_is_estimated(env):
    env.primary.report_stream_usage = False
    events = parse_sse(stream(env).text)
    assert events[-1][1]["usage"]["estimated"] is True
    assert env.gw.ledger.records[-1].tokens_estimated


def test_stream_spend_counts_toward_budget(env):
    before = env.gw.budgets.status("alpha").spent_usd
    stream(env)
    assert env.gw.budgets.status("alpha").spent_usd > before


def test_stream_respects_hard_budget():
    from .conftest import config

    env = Env(config(teams__alpha__monthly_budget_usd=0.0000001))
    env.chat(text="spend")
    resp = stream(env)
    assert resp.status_code == 429
