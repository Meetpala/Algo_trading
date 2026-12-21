"""Operator-token hardening: gated Kite login, hardened cookie, no token in the page, attempt limiting."""
from unittest.mock import MagicMock

from apex3.config import AppConfig
from apex3.dashboard.app import create_app
from apex3.strategy.engine import StrategyEngine

TOKEN = "s3cret-operator-token"
EXTERNAL = {"REMOTE_ADDR": "203.0.113.50"}  # documentation-range address, i.e. not loopback
BEHIND_CADDY = {"REMOTE_ADDR": "203.0.113.50", "HTTP_X_FORWARDED_PROTO": "https"}
LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}
CSRF = {"Origin": "http://localhost"}


def _client(monkeypatch, token=TOKEN):
    monkeypatch.setenv("DASHBOARD_API_TOKEN", token)
    cfg = AppConfig()
    object.__setattr__(cfg.dashboard, "host", "0.0.0.0")  # same as the VM's `--host 0.0.0.0`
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    engine = StrategyEngine(cfg, broker, MagicMock())
    return create_app(engine, cfg, MagicMock()).test_client()


def _pause(client, token=None):
    headers = dict(CSRF)
    if token is not None:
        headers["X-Operator-Token"] = token
    return client.post("/api/pause", json={}, headers=headers, environ_overrides=EXTERNAL)


def test_kite_login_stays_usable_without_a_token(monkeypatch):
    """He signs in to Zerodha from his phone every morning: /login/kite must never be gated."""
    client = _client(monkeypatch)
    res = client.get("/login/kite", environ_overrides=EXTERNAL)
    assert res.status_code in (302, 400)
    if res.status_code == 302:
        assert "kite.zerodha.com" in res.headers["Location"]


def test_public_login_entry_points_are_rate_limited(monkeypatch):
    client = _client(monkeypatch)
    for _ in range(10):
        assert client.get("/login/kite", environ_overrides=EXTERNAL).status_code in (302, 400)

    limited = client.get("/login/kite", environ_overrides=EXTERNAL)
    assert limited.status_code == 429
    assert limited.headers.get("Retry-After") == "300"

    # The OAuth return shares the same budget and the same block.
    assert client.get("/auth/callback?request_token=x", environ_overrides=EXTERNAL).status_code == 429


def test_morning_login_flow_completes_from_a_phone_browser(monkeypatch, tmp_path):
    """One /login/kite then one /auth/callback must still authorise the dashboard over HTTPS."""
    env_scratch = tmp_path / ".env"
    env_scratch.write_text("APEX3_MODE=live\nKITE_ACCESS_TOKEN=old_expired_tok\n", encoding="utf-8")
    monkeypatch.setenv("APEX3_ENV_FILE", str(env_scratch))

    client = _client(monkeypatch)
    assert client.get("/login/kite", environ_overrides=BEHIND_CADDY).status_code in (302, 400)

    fake_kite = MagicMock()
    fake_kite.generate_session.return_value = {"access_token": "fresh_access_token_123"}
    monkeypatch.setattr("kiteconnect.KiteConnect", MagicMock(return_value=fake_kite))

    res = client.get("/auth/callback?request_token=one_time_token", environ_overrides=BEHIND_CADDY)
    assert res.status_code == 302, res.get_data(as_text=True)[:300]
    assert res.headers["Location"].startswith("/?auth=")
    cookie = res.headers.get("Set-Cookie", "")
    assert "apex3_auth=" in cookie and "HttpOnly" in cookie and "Secure" in cookie

    # The browser follows the redirect already authorised, and the dashboard APIs answer.
    assert client.get(res.headers["Location"], environ_overrides=BEHIND_CADDY).status_code == 200
    assert client.get("/api/status", environ_overrides=BEHIND_CADDY).status_code == 200


def test_daily_login_entry_points_stay_reachable(monkeypatch):
    """The healthcheck and the OAuth return must keep working without the token."""
    client = _client(monkeypatch)
    assert client.get("/ping", environ_overrides=EXTERNAL).status_code == 200
    assert client.get("/health", environ_overrides=EXTERNAL).status_code in (200, 503)
    assert client.get("/auth/callback", environ_overrides=EXTERNAL).status_code in (200, 400, 500)


def test_operator_cookie_is_httponly_and_secure_behind_the_proxy(monkeypatch):
    client = _client(monkeypatch)
    res = client.get(f"/?token={TOKEN}", environ_overrides=BEHIND_CADDY)
    cookie = res.headers.get("Set-Cookie", "")
    assert "apex3_auth=" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=Lax" in cookie


def test_operator_cookie_stays_usable_on_plain_http_loopback(monkeypatch):
    """Local operation on 127.0.0.1 over http must not set a cookie the browser will drop."""
    client = _client(monkeypatch)
    res = client.get(f"/?token={TOKEN}", environ_overrides=LOOPBACK)
    cookie = res.headers.get("Set-Cookie", "")
    assert "apex3_auth=" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" not in cookie


def test_page_never_carries_or_stores_the_operator_token(monkeypatch):
    client = _client(monkeypatch)
    body = client.get("/", environ_overrides=EXTERNAL).get_data(as_text=True)
    assert TOKEN not in body
    assert "apex3_operator_token" not in body          # no localStorage/sessionStorage copy
    assert "document.cookie" not in body               # the page cannot write the auth cookie
    assert "X-Operator-Token" not in body              # authorisation rides the httpOnly cookie
    assert "?token=" in body                           # the prompt path still exists


def test_failed_token_attempts_get_rate_limited(monkeypatch):
    client = _client(monkeypatch)
    for _ in range(5):
        assert _pause(client, token="wrong").status_code == 401
    limited = _pause(client, token="wrong")
    assert limited.status_code == 429
    assert limited.headers.get("Retry-After") == "300"


def test_a_correct_token_still_works_while_the_address_is_blocked(monkeypatch):
    """The operator can never lock himself out of his own dashboard."""
    client = _client(monkeypatch)
    for _ in range(6):
        _pause(client, token="wrong")
    assert _pause(client, token="wrong").status_code == 429

    ok = client.post(
        "/api/pause", json={"pause": True},
        headers={"Origin": "http://localhost", "X-Operator-Token": TOKEN},
        environ_overrides=EXTERNAL,
    )
    assert ok.status_code == 200 and ok.get_json()["is_paused"] is True

    # A success clears the block for that address.
    assert _pause(client, token="wrong").status_code == 401


def test_unauthenticated_polling_never_trips_the_limiter(monkeypatch):
    """A dashboard open without a token polls /api/status; that must not count as guessing."""
    client = _client(monkeypatch)
    for _ in range(30):
        assert client.get("/api/status", environ_overrides=EXTERNAL).status_code == 401
    authed = client.get("/api/status", headers={"X-Operator-Token": TOKEN}, environ_overrides=EXTERNAL)
    assert authed.status_code == 200


def test_stale_cookie_is_dropped_instead_of_counting_forever(monkeypatch):
    client = _client(monkeypatch)
    client.set_cookie("apex3_auth", "rotated-away-token")
    res = client.get("/api/status", environ_overrides=EXTERNAL)
    assert res.status_code == 401
    assert "apex3_auth=;" in res.headers.get("Set-Cookie", "") or "Expires=" in res.headers.get("Set-Cookie", "")
