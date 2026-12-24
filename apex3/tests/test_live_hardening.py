"""Deployment and money-safety guards: image contents, build identity, double-submit."""
import pathlib
from unittest.mock import MagicMock

from apex3.config import AppConfig
from apex3.dashboard.app import create_app
from apex3.strategy.engine import StrategyEngine

TOKEN = "s3cret-operator-token"
EXTERNAL = {"REMOTE_ADDR": "203.0.113.50"}
ROOT = pathlib.Path(__file__).resolve().parents[2]


def _client(monkeypatch):
    monkeypatch.setenv("DASHBOARD_API_TOKEN", TOKEN)
    cfg = AppConfig()
    object.__setattr__(cfg.dashboard, "host", "0.0.0.0")
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    engine = StrategyEngine(cfg, broker, MagicMock())
    return create_app(engine, cfg, MagicMock()).test_client()


def test_dockerignore_keeps_secrets_and_runtime_state_out_of_the_image():
    """`COPY . /app` bakes whatever the build context holds into the image layer."""
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    patterns = {ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")}
    for must in (".env", ".env.*", "*.env.local", "logs/", "info.log", "apex3_journal.db"):
        assert must in patterns, f".dockerignore no longer excludes {must}"


def test_health_reports_the_running_commit_and_process_uptime(monkeypatch):
    monkeypatch.setenv("APEX3_GIT_SHA", "abc1234def")
    body = _client(monkeypatch).get("/health", environ_overrides=EXTERNAL).get_json()
    assert body["commit"] == "abc1234def"
    assert body["process"]["uptime_sec"] >= 0
    assert "T" in body["process"]["started_at_ist"]


def test_test_order_refuses_a_second_order_inside_the_cooldown(monkeypatch):
    """A double-click on the dashboard button must not become two live broker orders."""
    monkeypatch.setenv("APEX3_ENABLE_TEST_ORDER", "true")
    client = _client(monkeypatch)
    headers = {"X-Operator-Token": TOKEN, "Origin": "http://localhost"}
    payload = {"symbol": "IDEA", "price": 1.0}

    first = client.post("/api/test_order", json=payload, headers=headers, environ_overrides=EXTERNAL)
    assert first.status_code == 200, first.get_data(as_text=True)
    assert first.get_json()["status"] == "success"

    second = client.post("/api/test_order", json=payload, headers=headers, environ_overrides=EXTERNAL)
    assert second.status_code == 429
    assert "already placed" in second.get_json()["message"]


def test_dashboard_buttons_are_guarded_against_double_submit(monkeypatch):
    body = _client(monkeypatch).get("/", environ_overrides=EXTERNAL).get_data(as_text=True)
    assert "withBusyButton" in body
    for button in ("btn-test-order", "btn-pause", "btn-flatten", "btn-watchlist"):
        assert f'id="{button}"' in body
