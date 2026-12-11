"""Operator token must never be disclosed to unauthenticated network clients."""
from unittest.mock import MagicMock

from apex3.config import AppConfig
from apex3.dashboard.app import create_app
from apex3.strategy.engine import StrategyEngine

EXTERNAL = {"REMOTE_ADDR": "203.0.113.50"}  # documentation-range address, i.e. not loopback


def _client(monkeypatch, token="s3cret-operator-token"):
    monkeypatch.setenv("DASHBOARD_API_TOKEN", token)
    cfg = AppConfig()
    object.__setattr__(cfg.dashboard, "host", "0.0.0.0")  # same as the VM's `--host 0.0.0.0`
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    engine = StrategyEngine(cfg, broker, MagicMock())
    return create_app(engine, cfg, MagicMock()).test_client()


def test_public_dashboard_page_does_not_leak_operator_token(monkeypatch):
    client = _client(monkeypatch)
    res = client.get("/", environ_overrides=EXTERNAL)
    assert res.status_code == 200
    assert "s3cret-operator-token" not in res.get_data(as_text=True)


def test_mutating_endpoints_reject_unauthenticated_external_clients(monkeypatch):
    client = _client(monkeypatch)
    hdrs = {"Origin": "http://localhost"}
    for path in ("/api/emergency_flatten", "/api/pause", "/api/test_order", "/api/set_token", "/api/watchlist"):
        r = client.post(path, json={}, headers=hdrs, environ_overrides=EXTERNAL)
        assert r.status_code == 401, path
    assert client.get("/api/status", environ_overrides=EXTERNAL).status_code == 401


def test_valid_operator_token_still_authorizes(monkeypatch):
    client = _client(monkeypatch)
    ok = client.post(
        "/api/pause", json={"pause": True},
        headers={"X-Operator-Token": "s3cret-operator-token", "Origin": "http://localhost"},
        environ_overrides=EXTERNAL,
    )
    assert ok.status_code == 200 and ok.get_json()["is_paused"] is True
    bad = client.post(
        "/api/pause", json={"pause": False},
        headers={"X-Operator-Token": "wrong", "Origin": "http://localhost"},
        environ_overrides=EXTERNAL,
    )
    assert bad.status_code == 401


def test_health_and_oauth_callback_stay_reachable_without_token(monkeypatch):
    client = _client(monkeypatch)
    assert client.get("/ping", environ_overrides=EXTERNAL).status_code == 200
    assert client.get("/health", environ_overrides=EXTERNAL).status_code in (200, 503)
    assert client.get("/login/kite", environ_overrides=EXTERNAL).status_code in (302, 400)


def test_stream_and_cookie_authorization(monkeypatch):
    client = _client(monkeypatch)
    # 1. Unauthenticated external client cannot access stream
    assert client.get("/api/stream", environ_overrides=EXTERNAL).status_code == 401

    # 2. Authenticated with query param token
    res_query = client.get("/api/stream?token=s3cret-operator-token&limit=1", environ_overrides=EXTERNAL)
    assert res_query.status_code == 200
    assert "text/event-stream" in res_query.content_type

    # 3. Cookie authorization works without headers
    client.set_cookie("apex3_auth", "s3cret-operator-token")
    res_cookie = client.get("/api/status", environ_overrides=EXTERNAL)
    assert res_cookie.status_code == 200
    assert res_cookie.get_json()["timestamp_ist"] is not None



def test_auth_query_hint_never_authorizes_a_visitor(monkeypatch):
    """`/?auth=success` is a display hint; it must not unlock the dashboard for whoever opens it."""
    client = _client(monkeypatch)
    for hint in ("success", "already_active"):
        res = client.get(f"/?auth={hint}", environ_overrides=EXTERNAL)
        assert "s3cret-operator-token" not in res.get_data(as_text=True)
    assert client.get("/api/status", environ_overrides=EXTERNAL).status_code == 401


def test_failed_oauth_callback_reveals_nothing(monkeypatch):
    client = _client(monkeypatch)
    res = client.get("/auth/callback?request_token=<script>x</script>", environ_overrides=EXTERNAL)
    body = res.get_data(as_text=True)
    assert "s3cret-operator-token" not in body
    assert "<script>x</script>" not in body
    assert "s3cret-operator-token" not in (res.headers.get("Set-Cookie") or "")
    assert client.get("/api/status", environ_overrides=EXTERNAL).status_code == 401


def test_set_token_rejects_values_that_could_inject_env_lines(monkeypatch):
    client = _client(monkeypatch)
    hdrs = {"X-Operator-Token": "s3cret-operator-token", "Origin": "http://localhost"}
    r = client.post("/api/set_token", json={"access_token": "abcdefgh\nAPEX3_MODE=live"},
                    headers=hdrs, environ_overrides=EXTERNAL)
    assert r.status_code == 400


def test_raw_test_order_endpoint_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("APEX3_ENABLE_TEST_ORDER", raising=False)
    client = _client(monkeypatch)
    hdrs = {"X-Operator-Token": "s3cret-operator-token", "Origin": "http://localhost"}
    r = client.post("/api/test_order", json={}, headers=hdrs, environ_overrides=EXTERNAL)
    assert r.status_code == 403
