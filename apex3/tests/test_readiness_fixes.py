"""Tests for the readiness fixes: clock gate, token resolution, forced-exit MARKET flag,
and the container's non-root user. No network, no broker, no live orders.
"""
import importlib.util
import pathlib
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from apex3.config import load_config
from apex3.models import OrderRequest, OrderType, Side
from apex3.strategy.clock import ClockGuard

IST = ZoneInfo("Asia/Kolkata")
ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


# ------------------------------------------------------------------- config
def test_clock_and_execution_defaults_are_safe():
    cfg = load_config()
    assert cfg.clock.max_skew_seconds > 0
    assert cfg.clock.totp_warn_seconds > cfg.clock.max_skew_seconds
    # Forced-exit MARKET orders must stay off unless the operator turns them on.
    assert cfg.allow_market_orders_on_flatten is False


# -------------------------------------------------------------------- clock
def test_clock_guard_accepts_a_small_skew():
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST)
    status = ClockGuard(max_skew_seconds=5.0).observe(
        [now - timedelta(seconds=1), now - timedelta(seconds=2)], now
    )
    assert status.ok is True
    assert status.samples == 2
    # exchange timestamps are in the past, so a positive skew means local is ahead
    assert 0.5 <= status.skew_seconds <= 2.5


def test_clock_guard_blocks_a_large_skew_and_flags_totp():
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST)
    status = ClockGuard(max_skew_seconds=5.0, totp_warn_seconds=25.0).observe(
        [now - timedelta(seconds=40), now - timedelta(seconds=42)], now
    )
    assert status.ok is False
    assert status.totp_at_risk is True
    assert "TOTP" in status.reason
    assert "CLOCK" not in status.reason  # reason text stays human, the code carries the tag


def test_clock_guard_does_not_judge_without_enough_samples():
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST)
    guard = ClockGuard(max_skew_seconds=1.0, min_samples=2)
    assert guard.observe([now - timedelta(seconds=60)], now).ok is True
    assert guard.observe([], now).ok is True


def test_clock_guard_ignores_naive_timestamps():
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST)
    status = ClockGuard(min_samples=2).observe([None, None, None], now)
    assert status.ok is True and status.samples == 0


# --------------------------------------------------------- angel token lookup
def _provider():
    mod = importlib.util.module_from_spec(
        importlib.util.spec_from_file_location(
            "angel_provider", ROOT / "apex3/broker/angel_data_provider.py"
        )
    )
    return mod


def test_angel_resolves_an_alias_symbol_from_the_static_map():
    from apex3.broker.angel_data_provider import AngelDataProvider

    provider = AngelDataProvider.__new__(AngelDataProvider)  # no __init__, no network
    provider._token_cache = {"NIFTY": "99926000"}
    provider._smart_api = None
    provider._auth_token = None
    assert provider.resolve_token("NIFTY 50") == "99926000"


def test_angel_resolves_an_unmapped_symbol_via_search_scrip():
    from apex3.broker.angel_data_provider import AngelDataProvider

    provider = AngelDataProvider.__new__(AngelDataProvider)
    provider._token_cache = {}
    provider._auth_token = "jwt"
    api = MagicMock()
    api.searchScrip.return_value = {
        "status": True,
        "data": [
            {"tradingsymbol": "NEWSTOCK-EQ", "symboltoken": "54321"},
            {"tradingsymbol": "NEWSTOCK-BE", "symboltoken": "99999"},
        ],
    }
    provider._smart_api = api

    assert provider.resolve_token("NEWSTOCK") == "54321"
    # cached, so the second call does not hit the API again
    assert provider.resolve_token("NEWSTOCK") == "54321"
    assert api.searchScrip.call_count == 1


def test_angel_fails_closed_when_nothing_resolves():
    from apex3.broker.angel_data_provider import AngelDataProvider

    provider = AngelDataProvider.__new__(AngelDataProvider)
    provider._token_cache = {}
    provider._auth_token = "jwt"
    api = MagicMock()
    api.searchScrip.return_value = {"status": True, "data": []}
    provider._smart_api = api

    assert provider.resolve_token("NOSUCHTHING") == ""


# ------------------------------------------------- forced-exit MARKET behaviour
def _kite_adapter(allow_market_flatten: bool):
    from apex3.broker.kite_adapter import KiteAdapter

    adapter = KiteAdapter(api_key="k", access_token="t", live_enabled=True,
                          allow_market_flatten=allow_market_flatten)
    adapter._kite = MagicMock()
    adapter._kite.place_order.return_value = "OID123"
    return adapter


def test_market_order_blocked_by_default():
    adapter = _kite_adapter(allow_market_flatten=False)
    req = OrderRequest(symbol="ITC", side=Side.SELL, quantity=1, order_type=OrderType.MARKET,
                       price=0.0, allow_market=True)
    with pytest.raises(ValueError, match="NSE_ALGO_COMPLIANCE_BLOCK"):
        adapter.place_order(req)
    adapter._kite.place_order.assert_not_called()


def test_market_order_allowed_for_forced_exit_when_enabled():
    adapter = _kite_adapter(allow_market_flatten=True)
    req = OrderRequest(symbol="ITC", side=Side.SELL, quantity=1, order_type=OrderType.MARKET,
                       price=0.0, allow_market=True, variety="regular")
    assert adapter.place_order(req) == "OID123"
    kwargs = adapter._kite.place_order.call_args.kwargs
    assert kwargs["order_type"] == "MARKET"
    assert kwargs["price"] == 0.0


def test_market_order_without_the_forced_exit_marker_is_still_blocked():
    adapter = _kite_adapter(allow_market_flatten=True)
    req = OrderRequest(symbol="ITC", side=Side.SELL, quantity=1, order_type=OrderType.MARKET,
                       price=0.0, allow_market=False, variety="regular")
    with pytest.raises(ValueError, match="NSE_ALGO_COMPLIANCE_BLOCK"):
        adapter.place_order(req)


def test_limit_order_still_requires_a_price():
    adapter = _kite_adapter(allow_market_flatten=True)
    req = OrderRequest(symbol="ITC", side=Side.BUY, quantity=1, order_type=OrderType.LIMIT, price=0.0)
    with pytest.raises(ValueError, match="positive limit price"):
        adapter.place_order(req)


# ------------------------------------------------------------- container user
def test_dockerfile_runs_as_the_non_root_user():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "USER apex3" in dockerfile
    assert "chown -R apex3:apex3 /app" in dockerfile
    # the old world-writable logs directory is gone
    assert "chmod -R 777" not in dockerfile


def test_deploy_script_hands_the_mounts_to_the_container_uid():
    script = (ROOT / "deploy_cloud.sh").read_text()
    assert "chown -R 1000:1000" in script


# --------------------------------------------------- engine wiring (decision)
def test_engine_builds_a_clock_block_decision(tmp_path):
    from apex3.broker.paper import PaperBroker
    from apex3.journal.sqlite_journal import Journal
    from apex3.models import Decision
    from apex3.strategy.clock import ClockStatus
    from apex3.strategy.engine import StrategyEngine

    cfg = load_config()
    engine = StrategyEngine(config=cfg, broker=PaperBroker(initial_margin=21000.0),
                            journal=Journal(db_path=str(tmp_path / "clock.db")))
    now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST)
    status = ClockStatus(ok=False, skew_seconds=42.0, samples=5,
                         reason="local clock is +42.00s from the exchange", totp_at_risk=True)

    decision = engine.clock_block_decision(status, now)
    assert decision.decision == Decision.WAIT
    assert "CLOCK_SKEW_EXCEEDED" in decision.reason_codes
    assert "42.00s" in decision.explanation
