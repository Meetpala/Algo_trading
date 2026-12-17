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


def test_page_refresh_and_callback_retry_never_pause_or_break_live_session(monkeypatch, tmp_path):
    """Verify token activation + repeated page refreshes + boot status calls preserve live trading and valid .env."""
    env_scratch = tmp_path / ".env"
    env_scratch.write_text("APEX3_MODE=live\nKITE_ACCESS_TOKEN=old_expired_tok\n", encoding="utf-8")
    monkeypatch.setenv("APEX3_ENV_FILE", str(env_scratch))
    monkeypatch.setenv("DASHBOARD_API_TOKEN", "s3cret-operator-token")

    cfg = AppConfig()
    object.__setattr__(cfg, "mode", "live")
    object.__setattr__(cfg.dashboard, "host", "0.0.0.0")
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    broker.get_historical.return_value = []
    broker.get_quote.return_value = MagicMock(is_fresh=False, last_price=0.0)
    broker.get_margins.return_value = MagicMock(equity_available=25000.0, equity_used=0.0, collateral=0.0, net_value=25000.0)
    broker.get_orders.return_value = []
    broker._kite = MagicMock()
    broker._access_token = "old_expired_tok"
    del broker.execution_broker  # MagicMock auto-creates sub-mocks on getattr; simulate direct broker adapter
    engine = StrategyEngine(cfg, broker, MagicMock())
    engine.reconcile_and_backfill_late_start = MagicMock(
        return_value={"is_clean": True, "unprotected_positions": []}
    )
    app = create_app(engine, cfg, MagicMock())
    client = app.test_client()

    # 1. Activate fresh token
    hdrs = {"X-Operator-Token": "s3cret-operator-token", "Origin": "http://localhost"}
    r_tok = client.post("/api/set_token", json={"access_token": "live_active_tok_987"}, headers=hdrs, environ_overrides=EXTERNAL)
    assert r_tok.status_code == 200
    assert r_tok.get_json()["strategy_resumed"] is True
    assert engine.is_paused is False
    assert broker._access_token == "live_active_tok_987"
    assert "KITE_ACCESS_TOKEN=live_active_tok_987" in env_scratch.read_text(encoding="utf-8")

    # 2. Simulate repeated browser page refreshes on /, /?auth=success, /api/status, /health (even before first tick)
    client.set_cookie("apex3_auth", "s3cret-operator-token")
    for _ in range(3):
        assert client.get("/", environ_overrides=EXTERNAL).status_code == 200
        assert client.get("/?auth=success", environ_overrides=EXTERNAL).status_code == 200
        st = client.get("/api/status", environ_overrides=EXTERNAL)
        assert st.status_code == 200
        assert st.get_json()["is_paused"] is False
        assert client.get("/health", environ_overrides=EXTERNAL).status_code == 200

    # Verify get_historical never received (None, None) when latest_regime_eval was None
    for call in broker.get_historical.call_args_list:
        assert call.args[2] is not None and call.args[3] is not None

    # 3. Re-refreshing /auth/callback with an already-used request_token never pauses engine or clears active token
    r_retry = client.get("/auth/callback?request_token=used_once_token", environ_overrides=EXTERNAL)
    assert r_retry.status_code == 500
    assert engine.is_paused is False
    assert broker._access_token == "live_active_tok_987"
    assert "KITE_ACCESS_TOKEN=live_active_tok_987" in env_scratch.read_text(encoding="utf-8")

