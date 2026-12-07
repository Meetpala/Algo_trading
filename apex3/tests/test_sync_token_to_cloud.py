import io
import json

import pytest

from scripts import sync_token_to_cloud as sync_tool


def test_cloud_url_requires_explicit_https_origin(monkeypatch):
    monkeypatch.delenv("APEX3_CLOUD_URL", raising=False)
    monkeypatch.delenv("CLOUD_BASE_URL", raising=False)

    with pytest.raises(ValueError, match="Set APEX3_CLOUD_URL"):
        sync_tool.resolve_cloud_base_url()
    with pytest.raises(ValueError, match="HTTPS origin"):
        sync_tool.resolve_cloud_base_url("http://example.test:5000")
    with pytest.raises(ValueError, match="HTTPS origin"):
        sync_tool.resolve_cloud_base_url("https://user:password@example.test")


def test_cloud_url_uses_configured_https_origin(monkeypatch):
    monkeypatch.setenv("APEX3_CLOUD_URL", "https://trade.example.test/")

    assert sync_tool.resolve_cloud_base_url() == "https://trade.example.test"


def test_push_requires_operator_token_before_network_call(monkeypatch):
    monkeypatch.delenv("DASHBOARD_API_TOKEN", raising=False)
    called = False

    def fail_if_called(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("network must not be called without the operator token")

    monkeypatch.setattr(sync_tool.urllib.request, "urlopen", fail_if_called)

    with pytest.raises(ValueError, match="DASHBOARD_API_TOKEN"):
        sync_tool.push_access_token_to_cloud("kite-secret", "https://trade.example.test")
    assert called is False


def test_push_sends_token_only_to_https_with_operator_authorization(monkeypatch):
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"status": "SUCCESS"}).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(sync_tool.urllib.request, "urlopen", fake_urlopen)

    result = sync_tool.push_access_token_to_cloud(
        "kite-secret",
        "https://trade.example.test",
        "operator-secret",
    )

    request = captured["request"]
    assert result == {"status": "SUCCESS"}
    assert request.full_url == "https://trade.example.test/api/set_token"
    assert request.get_header("Authorization") == "Bearer operator-secret"
    assert request.get_header("Origin") == "https://trade.example.test"
    assert json.loads(request.data.decode("utf-8")) == {"access_token": "kite-secret"}
    assert captured["timeout"] == 25


def test_status_verification_uses_operator_authorization_without_html_scraping(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"mode": "LIVE", "is_paused": True}).encode("utf-8")

    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        return Response()

    monkeypatch.setattr(sync_tool.urllib.request, "urlopen", fake_urlopen)

    result = sync_tool.verify_cloud_status("https://trade.example.test", "operator-secret")

    assert result["mode"] == "LIVE"
    assert captured["request"].full_url == "https://trade.example.test/api/status"
    assert captured["request"].get_header("Authorization") == "Bearer operator-secret"

