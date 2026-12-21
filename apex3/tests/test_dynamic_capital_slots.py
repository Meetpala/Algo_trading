"""Tests for runtime Zerodha fund fetching, minimum-capital guard, and dynamic slot scaling."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from apex3.broker.kite_adapter import KiteAdapter
from apex3.broker.paper import PaperBroker
from apex3.config import LimitsConfig, load_config
from apex3.journal.sqlite_journal import Journal
from apex3.models import (
    Candle,
    Decision,
    InstrumentInfo,
    MarginInfo,
    OrderMarginEstimate,
    OrderRequest,
    OrderState,
    OrderStatus,
    OrderType,
    PositionState,
    Product,
    Quote,
    Side,
)
from apex3.reconciliation.state_machine import PositionPhase
from apex3.strategy.engine import StrategyEngine
from apex3.strategy.sizer import (
    calculate_position_size,
    fetch_zerodha_live_capital,
    resolve_dynamic_max_slots,
    size_position,
)

IST = ZoneInfo("Asia/Kolkata")


def test_resolve_dynamic_max_slots_tiers():
    ok_zero, slots_zero, _ = resolve_dynamic_max_slots(0.50, configured_max_slots=2)
    assert not ok_zero and slots_zero == 0

    ok_low, slots_low, _ = resolve_dynamic_max_slots(14999.0, configured_max_slots=2)
    assert not ok_low and slots_low == 0

    ok_15k, slots_15k, _ = resolve_dynamic_max_slots(15000.0, configured_max_slots=2)
    assert ok_15k and slots_15k == 1

    ok_20k, slots_20k, _ = resolve_dynamic_max_slots(20000.0, configured_max_slots=2)
    assert ok_20k and slots_20k == 1

    ok_25k, slots_25k, _ = resolve_dynamic_max_slots(25000.0, configured_max_slots=2)
    assert ok_25k and slots_25k == 2

    ok_50k, slots_50k, _ = resolve_dynamic_max_slots(50000.0, configured_max_slots=2)
    assert ok_50k and slots_50k == 2


def test_kite_adapter_get_margins_reconstructs_net_equity_with_open_debits():
    adapter = KiteAdapter(api_key="k", access_token="t", live_enabled=False)
    adapter._kite = MagicMock()
    # Simulate Zerodha API when Rs. 20,000 account has Rs. 5,000 blocked in an open trade
    adapter._kite.margins.return_value = {
        "net": 15000.0,
        "available": {"live_balance": 15000.0, "collateral": 0.0},
        "utilised": {"debits": 5000.0},
    }

    margin = adapter.get_margins()
    assert margin.equity_available == 15000.0
    assert margin.equity_used == 5000.0
    assert margin.net_value == 20000.0


def test_fetch_zerodha_live_capital_does_not_fallback_on_zero_balance():
    kite = MagicMock()
    kite.margins.return_value = {
        "net": 0.0,
        "available": {"live_balance": 0.0, "collateral": 0.0},
        "utilised": {"debits": 0.0},
    }
    assert fetch_zerodha_live_capital(kite, fallback_capital=25000.0) == 0.0

    cfg = load_config().raw_dict
    cfg["account"]["fetch_live_zerodha_margin"] = True
    assert calculate_position_size(1000.0, 7.0, 1014.0, cfg, kite_client=kite) is None


def test_calculate_position_size_20k_live_uses_1_slot_and_160_risk():
    kite = MagicMock()
    kite.margins.return_value = {
        "net": 20000.0,
        "available": {"live_balance": 20000.0, "collateral": 0.0},
        "utilised": {"debits": 0.0},
    }
    cfg = load_config().raw_dict
    cfg["account"]["fetch_live_zerodha_margin"] = True
    risk_pct = float(cfg.get("risk_management", {}).get("risk_per_trade_pct", 0.0100))
    expected_risk_cap = 20000.0 * risk_pct

    res = calculate_position_size(1000.0, 7.0, 1014.0, cfg, kite_client=kite)
    assert res is not None
    assert res.planned_risk_inr <= expected_risk_cap
    assert res.quantity == int(expected_risk_cap // 7.0)


def test_size_position_slot2_uses_remaining_slots():
    cfg = load_config()
    limits = LimitsConfig(max_symbols=2, max_leverage=4.0, min_accepted_leverage=3.5, safety_reserve_pct=5.0)
    inst = InstrumentInfo(symbol="ITC", exchange="NSE", tick_size=0.05, lot_size=1)
    # Total equity = 40,000; Slot 1 used 10,000 leaving 30,000 free
    m = MarginInfo(equity_available=30000.0, equity_used=10000.0, net_value=40000.0)
    res = size_position(
        symbol="ITC",
        side=Side.BUY,
        entry_price=400.0,
        stop_price=397.2,
        num_qualified_symbols=1,
        margin_info=m,
        instrument=inst,
        limits_config=limits,
        risk_config=cfg.risk,
        open_positions_count=1,
    )
    # Fair slot budget = (40,000 * 0.95 * 4) / 2 = 76,000 (instead of shrinking to 30,000*0.95*4/2 = 57,000)
    assert res.per_symbol_budget == 76000.0
    assert res.is_valid


def test_engine_blocks_below_15k_and_trades_1_slot_at_20k_sequentially_same_day(tmp_path):
    cfg = load_config()
    journal = Journal(db_path=str(tmp_path / "dyn.db"))
    broker = PaperBroker(initial_margin=10000.0)
    engine = StrategyEngine(config=cfg, broker=broker, journal=journal)

    t_eval = datetime(2026, 10, 21, 10, 0, tzinfo=IST)

    # 1. With Rs. 10,000 (< 15,000), new entries are blocked with BELOW_MINIMUM_CAPITAL
    decisions_low = engine.evaluate_step(t_eval)
    assert any("BELOW_MINIMUM_CAPITAL" in d.reason_codes for d in decisions_low)
    assert engine.latest_effective_max_slots == 0

    # 2. User deposits Rs. 10,000 -> runtime balance becomes Rs. 20,000 -> engine dynamically switches to 1 slot
    broker._margin_available = 20000.0
    broker._margin_used = 0.0
    decisions_20k = engine.evaluate_step(t_eval)
    assert not any("BELOW_MINIMUM_CAPITAL" in d.reason_codes for d in decisions_20k)
    assert engine.latest_effective_max_slots == 1

    # 3. With 1 active position at Rs. 20,000, a concurrent 2nd slot is blocked (1/1)
    pos = engine.state_machine.get_or_create_position("TRENT")
    pos.phase = PositionPhase.OPEN_PROTECTED
    pos.side = Side.BUY
    pos.quantity = 5
    pos.average_entry = 3000.0
    pos.initial_stop_price = 2979.0
    pos.current_stop_price = 2979.0
    pos.target_price = 3042.0
    pos.r_value = 21.0
    pos.strategy_tag = "APEX3_TEST"
    broker._fixture_quotes["TRENT"] = Quote(
        symbol="TRENT",
        exchange="NSE",
        last_price=3005.0,
        bid=3004.5,
        ask=3005.5,
        volume=10000,
        timestamp=t_eval,
        is_fresh=True,
    )
    hist_calls = {"count": 0}
    orig_get_hist = broker.get_historical
    def tracked_get_hist(*args, **kwargs):
        hist_calls["count"] += 1
        return orig_get_hist(*args, **kwargs)
    broker.get_historical = tracked_get_hist

    decisions_slot1_open = engine.evaluate_step(t_eval)
    assert engine.latest_effective_max_slots == 1
    assert hist_calls["count"] == 0  # Entry scanning blocked while 1/1 slot is open
    assert all(d.decision == Decision.MANAGE for d in decisions_slot1_open)

    # 4. After Slot 1 closes on the same day (Rs. 20,250 live balance), engine scans & can enter another trade!
    pos.phase = PositionPhase.CLOSED
    pos.quantity = 0
    broker._margin_available = 20250.0
    broker._margin_used = 0.0
    decisions_after_exit = engine.evaluate_step(t_eval + timedelta(minutes=25))
    assert hist_calls["count"] > 0  # Entry scanning resumed for next same-day opportunity
    assert not any("MAX_POSITIONS_REACHED" in d.reason_codes for d in decisions_after_exit)
    assert engine.latest_effective_max_slots == 1
    assert engine.latest_live_equity_inr == 20250.0

    # 5. Adding funds to Rs. 30,000 (>= 25,000) automatically scales to 2 concurrent slots
    broker._margin_available = 30000.0
    engine.evaluate_step(t_eval + timedelta(minutes=30))
    assert engine.latest_effective_max_slots == 2


def test_live_margin_read_failure_does_not_fall_back_to_config_capital():
    """A live client that raises must not become a hardcoded capital figure."""
    kite = MagicMock()
    kite.margins.side_effect = RuntimeError("network down")

    assert fetch_zerodha_live_capital(kite, fallback_capital=25000.0) == 0.0

    cfg = load_config().raw_dict
    cfg["account"]["fetch_live_zerodha_margin"] = True
    # No capital established -> sizing refuses instead of trading a guess.
    assert calculate_position_size(1000.0, 7.0, 1014.0, cfg, kite_client=kite) is None
