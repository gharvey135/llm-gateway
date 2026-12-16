import os

from fastapi.testclient import TestClient

from llm_gateway.app import create_app

from .conftest import KEYS, Env, config

BODY = {"messages": [{"role": "user", "content": "hello"}], "temperature": 0}


def client(env=None):
    env = env or Env()
    return TestClient(create_app(env.gw)), env


def auth(team="alpha"):
    return {"Authorization": f"Bearer {KEYS[team]}"}


def test_chat_roundtrip_with_headers():
    c, _ = client()
    r = c.post("/v1/chat", json=BODY, headers=auth())
    assert r.status_code == 200
    body = r.json()
    assert body["provider"] == "primary" and body["usage"]["output_tokens"] > 0
    assert r.headers["X-Gateway-Cache"] == "miss"
    assert r.headers["X-Request-Id"] == body["id"]


def test_x_api_key_header_also_accepted():
    c, _ = client()
    assert c.post("/v1/chat", json=BODY, headers={"X-Api-Key": KEYS["alpha"]}).status_code == 200


def test_missing_key_is_401():
    c, _ = client()
    r = c.post("/v1/chat", json=BODY)
    assert r.status_code == 401 and r.json()["error"]["type"] == "invalid_api_key"


def test_invalid_body_is_400_with_reason():
    c, _ = client()
    r = c.post("/v1/chat", json={"messages": []}, headers=auth())
    assert r.status_code == 400 and "messages" in r.json()["error"]["message"]
    r = c.post("/v1/chat", json={"messages": [{"role": "assistant", "content": "x"}]}, headers=auth())
    assert r.status_code == 400


def test_cache_headers():
    c, _ = client()
    c.post("/v1/chat", json=BODY, headers=auth())
    assert c.post("/v1/chat", json=BODY, headers=auth()).headers["X-Gateway-Cache"] == "hit"
    r = c.post("/v1/chat", json=BODY, headers={**auth(), "Cache-Control": "no-cache"})
    assert r.headers["X-Gateway-Cache"] == "bypass"
    hot = {**BODY, "temperature": 1.0}
    c.post("/v1/chat", json=hot, headers={**auth(), "X-Gateway-Cache": "force"})
    assert c.post("/v1/chat", json=hot, headers={**auth(), "X-Gateway-Cache": "force"}).headers["X-Gateway-Cache"] == "hit"


def test_request_id_passthrough_is_sanitized():
    c, _ = client()
    r = c.post("/v1/chat", json=BODY, headers={**auth(), "X-Request-Id": "abc-123"})
    assert r.json()["id"] == "abc-123"
    r = c.post("/v1/chat", json={**BODY, "temperature": 0.5}, headers={**auth(), "X-Request-Id": "bad id; drop"})
    assert r.json()["id"] != "bad id; drop"


def test_usage_endpoint_shows_only_own_team():
    c, _ = client()
    c.post("/v1/chat", json=BODY, headers=auth())
    u = c.get("/v1/usage", headers=auth()).json()
    assert u["team"] == "alpha" and u["month_to_date_usd"] > 0 and u["state"] == "ok"
    assert c.get("/v1/usage", headers=auth("beta")).json()["month_to_date_usd"] == 0


def test_metrics_endpoint_prometheus_format():
    c, env = client()
    c.post("/v1/chat", json=BODY, headers=auth())
    env.primary.mode = "down"
    c.post("/v1/chat", json={**BODY, "temperature": 0.3}, headers=auth())
    text = c.get("/metrics").text
    assert "# TYPE gateway_requests_total counter" in text
    assert 'gateway_requests_total{cache="miss",provider="primary",status="200",team="alpha"} 1' in text
    assert 'gateway_provider_errors_total{kind="server_error",provider="primary"} 1' in text
    assert "gateway_request_latency_seconds_bucket" in text
    assert 'gateway_breaker_state{provider="primary"}' in text


def test_metrics_token_protects_endpoint(monkeypatch):
    monkeypatch.setenv("TEST_METRICS_TOKEN", "s3cret-token")
    c, _ = client(Env(config(server__metrics_token_env="TEST_METRICS_TOKEN")))
    assert c.get("/metrics").status_code == 401
    assert c.get("/metrics", headers={"Authorization": "Bearer s3cret-token"}).status_code == 200


def test_healthz_reports_breakers():
    c, _ = client()
    assert c.get("/healthz").json()["providers"] == {"primary": "closed", "backup": "closed"}


def test_create_app_from_shipped_fake_config():
    root = os.path.dirname(os.path.dirname(__file__))
    app = create_app(config_path=os.path.join(root, "config", "gateway.fake.yaml"))
    app.state.gateway.ledger.path = None  # don't write into the repo during tests
    c = TestClient(app)
    r = c.post("/v1/chat", json=BODY, headers={"Authorization": "Bearer gw-demo-search-key-0001"})
    assert r.status_code == 200 and r.json()["model"] == "claude-sonnet-5-5"
