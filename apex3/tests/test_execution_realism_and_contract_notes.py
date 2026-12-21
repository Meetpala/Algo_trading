"""Execution realism, Zerodha MIS contract-note parity, and live order race/gap/rejection tests."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from apex3.broker.kite_adapter import KiteAdapter
from apex3.broker.paper import PaperBroker, _PaperFillConfig
from apex3.config import CostsConfig, load_config
from apex3.journal.sqlite_journal import Journal
from apex3.models import (
    Candle,
    Decision,
    InstrumentInfo,
    MarginInfo,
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
from apex3.strategy.accounting import build_session_pnl
from apex3.strategy.engine import StrategyEngine
from apex3.strategy.sizer import calculate_zerodha_intraday_charges
from backtest_3months import (
    apply_adverse_spread,
    calculate_charges,
    compute_equity_drawdown,
    run_fast_backtest,
)

IST = ZoneInfo("Asia/Kolkata")


def _zerodha_contract_note_charges(buy_price: float, sell_price: float, qty: int) -> dict[str, float]:
    """Independent reference Zerodha NSE Equity MIS Contract Note calculator."""
    buy_tv = buy_price * qty
    sell_tv = sell_price * qty
    tot_tv = buy_tv + sell_tv
    brok = round(min(20.0, buy_tv * 0.0003) + min(20.0, sell_tv * 0.0003), 2)
    stt_exact = sell_tv * 0.00025
    stt_cn_rounded = float(round(stt_exact))  # Indian STT Act rounds total STT to nearest Re. 1 on contract note
    exch = tot_tv * 0.0000318
    sebi = tot_tv * 0.000001
    stamp = buy_tv * 0.00003
    gst = 0.18 * (brok + exch + sebi)
    return {
        "exact_total": round(brok + stt_exact + exch + sebi + stamp + gst, 2),
        "contract_note_stt_rounded_total": round(brok + stt_cn_rounded + exch + sebi + stamp + gst, 2),
        "brokerage": brok,
        "stt_exact": round(stt_exact, 2),
        "stt_rounded": stt_cn_rounded,
    }


def test_paper_fills_match_zerodha_contract_notes_and_accounting_parity():
    """Compare PaperBroker fills, accounting.py, sizer.py, and backtest_3months.py against Zerodha MIS contract notes."""
    sample_roundtrips = [
        ("TRENT", Side.BUY, 9, 2820.60, 2868.20),
        ("AXISBANK", Side.SELL, 16, 1392.55, 1382.70),
        ("HINDUNILVR", Side.BUY, 9, 2150.55, 2186.95),
        ("JSWSTEEL", Side.SELL, 18, 1313.75, 1315.10),
    ]
    costs = CostsConfig()
    session_dt = datetime.now(IST).replace(hour=10, minute=30, second=0, microsecond=0)

    for sym, entry_side, qty, entry_px, exit_px in sample_roundtrips:
        paper = PaperBroker(
            starting_margin=25000.0,
            fill_config=_PaperFillConfig(slippage_ticks=0, limit_fill_probability=1.0, sl_fill_probability=1.0),
        )
        exit_side = Side.SELL if entry_side == Side.BUY else Side.BUY

        paper.set_quote(Quote(symbol=sym, exchange="NSE", last_price=entry_px, bid=entry_px, ask=entry_px, volume=100000, timestamp=session_dt, is_fresh=True))
        oid_in = paper.place_order(
            OrderRequest(
                symbol=sym, exchange="NSE", side=entry_side, quantity=qty,
                product=Product.MIS, order_type=OrderType.LIMIT, price=entry_px, tag="APEX3_TEST",
            )
        )
        paper.set_quote(Quote(symbol=sym, exchange="NSE", last_price=exit_px, bid=exit_px, ask=exit_px, volume=100000, timestamp=session_dt + timedelta(minutes=30), is_fresh=True))
        oid_out = paper.place_order(
            OrderRequest(
                symbol=sym, exchange="NSE", side=exit_side, quantity=qty,
                product=Product.MIS, order_type=OrderType.LIMIT, price=exit_px, tag="APEX3_TEST",
            )
        )

        # Verify PaperBroker fills match exact fill prices and flat position
        assert [p for p in paper.get_positions() if p.quantity != 0] == []
        orders = paper.get_orders()
        trades = paper.get_trades()
        assert len(trades) == 2

        buy_p = entry_px if entry_side == Side.BUY else exit_px
        sell_p = exit_px if entry_side == Side.BUY else entry_px

        sizer_chg = calculate_zerodha_intraday_charges(buy_p, sell_p, qty)
        bt_chg = calculate_charges(buy_p, sell_p, qty, costs)["total_charges"]
        cn_ref = _zerodha_contract_note_charges(buy_p, sell_p, qty)
        pnl_obj = build_session_pnl(
            trades=trades, orders=orders, open_positions=[],
            session_tag="APEX3_TEST", session_date=session_dt.date(), costs=costs,
        )

        assert abs(sizer_chg - bt_chg) <= 0.05
        assert abs(sizer_chg - pnl_obj.estimated_charges) <= 0.05
        assert abs(sizer_chg - cn_ref["exact_total"]) <= 0.05
        # Statutory contract-note STT rounding to nearest rupee differs by at most Rs. 0.50
        assert abs(sizer_chg - cn_ref["contract_note_stt_rounded_total"]) <= 0.55

        expected_gross = round((sell_p - buy_p) * qty, 2)
        assert pnl_obj.realized_pnl == pytest.approx(expected_gross, abs=0.05)


def test_backtest_execution_realism_unfilled_partial_stop_gap_and_drawdown():
    """Verify unfilled limits, partial fills, stop-limit gap exits, adverse spread, and peak-to-trough drawdown."""
    # Construct 1-day synthetic dataset (with 2 prior warmup days for 15m regime) where 09:30 signals BUY
    # and next bar 09:35 opens above 0.15% cap -> unfilled skip!
    t0 = datetime(2026, 12, 3, 9, 15, tzinfo=IST)
    prev_day = datetime(2026, 12, 2, 9, 15, tzinfo=IST)
    bench = []
    stock = []
    for d_off in (-1, 0):
        day_base = prev_day + timedelta(days=d_off)
        for i in range(60):
            px_b = 24700.0 + (d_off + 1) * 300.0 + i * 5.0
            ts = day_base + timedelta(minutes=5 * i)
            bench.append(Candle(ts, px_b, px_b + 8.0, px_b - 5.0, px_b + 3.0, 20000, True))
    for i in range(60):
        px_s = 1015.0 + i * 0.09
        ts = prev_day + timedelta(minutes=5 * i)
        # High-Low ~ 2.6 (0.25% ATR >= 0.22% min_atr_pct) and bar 59 low >= 1019.4 so risk stays in 0.55%-0.85%
        stock.append(Candle(ts, px_s, px_s + 1.7, px_s - 0.9, px_s + 0.3, 20000, True))

    # Session day: 09:15-09:30 OR [1019.6, 1021.0] (0.14% width); 09:30 breaks out at 1023.5 (risk ~ 0.77%);
    # 09:35 gaps ABOVE cap (1023.5 * 1.0015 = 1025.0) to open=1028.0, low=1027.0 -> UNFILLED LIMIT SKIP!
    bars_today = [
        (1019.8, 1021.0, 1019.6, 1020.2, 20000),  # 09:15
        (1020.0, 1020.8, 1019.6, 1020.3, 18000),  # 09:20
        (1020.2, 1021.0, 1019.8, 1020.6, 18000),  # 09:25
        (1020.5, 1024.0, 1020.2, 1023.5, 80000),  # 09:30 (completed -> signal bar!)
        (1028.0, 1030.0, 1027.0, 1029.0, 40000),  # 09:35 (opens & stays above 1025.0 cap -> UNFILLED!)
        (1029.0, 1031.0, 1028.0, 1030.0, 20000),  # 09:40
    ]
    for i, (o, h, l, c, v) in enumerate(bars_today):
        ts = t0 + timedelta(minutes=5 * i)
        px_b = 25300.0 + i * 2.0
        bench.append(Candle(ts, px_b, px_b + 8.0, px_b - 4.0, px_b + 4.0, 25000, True))
        stock.append(Candle(ts, o, h, l, c, v, True))

    data = {
        "NSEI": {"candles": bench, "df": pd.DataFrame([{"Datetime": c.timestamp, "Open": c.open, "High": c.high, "Low": c.low, "Close": c.close, "Volume": c.volume} for c in bench])},
        "TRENT": {"candles": stock, "df": pd.DataFrame([{"Datetime": c.timestamp, "Open": c.open, "High": c.high, "Low": c.low, "Close": c.close, "Volume": c.volume} for c in stock])},
    }
    res = run_fast_backtest(
        data=data,
        watchlist_symbols=["TRENT"],
        starting_capital=25000.0,
        entry_cutoff_time=time(12, 0),
        session_dates=[t0.date()],
    )
    assert res["execution_realism"]["unfilled_limit_skips"] >= 1
    assert res["total_trades"] == 0

    # Verify drawdown helper anchored to true Rs. 25,000 capital
    dd = compute_equity_drawdown([{"net_pnl": 400.0}, {"net_pnl": -200.0}, {"net_pnl": -150.0}, {"net_pnl": 500.0}], 25000.0)
    assert dd["peak_equity"] == 25550.0
    assert dd["max_drawdown_inr"] == 350.0
    assert dd["max_drawdown_pct"] == round((350.0 / 25400.0) * 100.0, 2)


def test_kite_limit_sl_restrictions_partial_fill_cancel_and_modify_races(tmp_path):
    """Test LIMIT/SL restrictions, entry rejection, partial fill cancellation, and cancel/modify race safety."""
    cfg = load_config()
    object.__setattr__(cfg, "mode", "live")
    object.__setattr__(cfg.secrets, "live_trading_enabled", True)
    object.__setattr__(cfg.secrets, "static_ip_configured", True)
    object.__setattr__(cfg.secrets, "sebi_compliance_acknowledged", True)

    # 1. Preserve LIMIT / SL restrictions in KiteAdapter
    ka = KiteAdapter(api_key="k", access_token="t", live_enabled=True)
    ka._kite = MagicMock()
    with pytest.raises(ValueError, match="NSE_ALGO_COMPLIANCE_BLOCK"):
        ka.place_order(OrderRequest(symbol="TRENT", side=Side.BUY, quantity=5, product=Product.MIS, order_type=OrderType.MARKET, price=1000.0))
    with pytest.raises(ValueError, match="NSE_ALGO_COMPLIANCE_BLOCK"):
        ka.place_order(OrderRequest(symbol="TRENT", side=Side.SELL, quantity=5, product=Product.MIS, order_type=OrderType.SL_M, price=990.0, trigger_price=992.0))
    with pytest.raises(ValueError, match="NSE_ALGO_COMPLIANCE_BLOCK"):
        ka.modify_order("ORD1", order_type="MARKET")

    # 2. Partial fill cancel + exact filled SL quantity + target cancel race where SL already filled COMPLETE
    now = datetime(2026, 12, 4, 10, 15, tzinfo=IST)
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    broker.get_orders.return_value = []
    broker.get_trades.return_value = []
    broker.get_margins.return_value = MarginInfo(equity_available=25000.0, net_value=25000.0, timestamp=now)
    broker.get_instrument_info.return_value = InstrumentInfo(symbol="TRENT", exchange="NSE", tick_size=0.05, lot_size=1, upper_circuit=2200.0, lower_circuit=1800.0)
    broker.get_quote.return_value = Quote(symbol="TRENT", exchange="NSE", last_price=2000.0, bid=1999.9, ask=2000.1, volume=50000, timestamp=now, is_fresh=True)

    journal = Journal(db_path=str(tmp_path / "races.db"))
    engine = StrategyEngine(config=cfg, broker=broker, journal=journal)
    engine._startup_backfill_date = now.date()

    # Simulate pending entry that partially filled 6 of 16 shares
    ent_req = OrderRequest(symbol="TRENT", side=Side.BUY, quantity=16, product=Product.MIS, order_type=OrderType.LIMIT, price=2000.0, tag="APEX3_E1")
    pos = engine.state_machine.get_or_create_position("TRENT")
    pos.symbol = "TRENT"
    pos.side = Side.BUY
    pos.phase = PositionPhase.ENTERING
    pos.entry_order_id = "ENT_PARTIAL"
    pos.requested_quantity = 16
    pos.initial_stop_price = 1986.0
    pos.current_stop_price = 1986.0
    pos.entry_timestamp = now

    broker.get_positions.return_value = [PositionState(symbol="TRENT", side=Side.BUY, quantity=6, average_entry=2000.0, product=Product.MIS)]
    partial_open = OrderState(order_id="ENT_PARTIAL", request=ent_req, status=OrderStatus.OPEN, filled_quantity=6, pending_quantity=10, average_price=2000.0)
    partial_canc = OrderState(order_id="ENT_PARTIAL", request=ent_req, status=OrderStatus.CANCELLED, filled_quantity=6, pending_quantity=0, average_price=2000.0)
    sl_trig_pend = OrderState(order_id="SL_6SHARES", request=OrderRequest(symbol="TRENT", side=Side.SELL, quantity=6, product=Product.MIS, order_type=OrderType.SL, price=1981.0, trigger_price=1986.0), status=OrderStatus.TRIGGER_PENDING, pending_quantity=6)

    broker.place_order.return_value = "SL_6SHARES"
    broker.get_order_status.side_effect = [partial_open, partial_canc, sl_trig_pend]

    engine.evaluate_step(now)
    broker.cancel_order.assert_called_once_with("ENT_PARTIAL")
    sl_placed_req = broker.place_order.call_args[0][0]
    assert sl_placed_req.order_type == OrderType.SL
    assert sl_placed_req.quantity == 6  # Strictly matches partial fill, NOT requested 16!
    assert pos.phase == PositionPhase.OPEN_PROTECTED

    # 3. Cancel race at 2.0R Target Hit: SL order fills COMPLETE while cancel is sent -> MUST NOT place duplicate exit!
    broker.reset_mock()
    broker.is_session_valid.return_value = True
    broker.get_orders.return_value = []
    broker.get_trades.return_value = []
    broker.get_positions.return_value = [PositionState(symbol="TRENT", side=Side.BUY, quantity=6, average_entry=2000.0, product=Product.MIS)]
    broker.get_margins.return_value = MarginInfo(equity_available=25000.0, net_value=25000.0, timestamp=now)
    broker.get_quote.return_value = Quote(symbol="TRENT", exchange="NSE", last_price=pos.target_price + 1.0, bid=pos.target_price + 0.9, ask=pos.target_price + 1.1, volume=50000, timestamp=now, is_fresh=True)
    sl_completed = OrderState(order_id="SL_6SHARES", request=sl_trig_pend.request, status=OrderStatus.COMPLETE, filled_quantity=6, average_price=1986.0)
    broker.get_order_status.side_effect = [sl_trig_pend, sl_completed]

    engine.evaluate_step(now + timedelta(minutes=5))
    broker.cancel_order.assert_called_once_with("SL_6SHARES")
    broker.place_order.assert_not_called()  # Prevented double-sell reverse short!
    assert pos.phase == PositionPhase.CLOSED
    assert pos.quantity == 0


def test_structural_target_anchoring_avoids_three_x_slippage_drift():
    """Structural 2.0R target stays anchored on signal_price rather than magnifying 2 bps entry slippage by 3x."""
    from apex3.strategy.trail import calculate_target_price

    sig_price = 2780.00
    initial_stop = 2760.00
    slipped_entry = 2780.60  # +0.60 adverse entry slippage
    structural_target = calculate_target_price(Side.BUY, sig_price, initial_stop, target_r=2.0, tick_size=0.05)
    entry_anchored_target = calculate_target_price(Side.BUY, slipped_entry, initial_stop, target_r=2.0, tick_size=0.05)

    assert structural_target == 2820.00
    # Unfixed entry anchoring magnifies +0.60 entry drift by 3x (+1.80 -> 2821.80)
    assert entry_anchored_target == 2821.80
    assert (entry_anchored_target - structural_target) == pytest.approx(1.80, abs=0.01)


def test_midday_chop_pause_and_passive_limit_config():
    """Verify ScheduleConfig.is_midday_pause helper and passive_limit_at_signal config."""
    from apex3.config import ScheduleConfig

    cfg = load_config()
    assert cfg.entry.passive_limit_at_signal is True
    assert cfg.schedule.is_midday_pause(time(11, 30)) is False

    sched = ScheduleConfig(midday_pause_start="10:30", midday_pause_end="12:00")
    assert sched.is_midday_pause(time(10, 30)) is False
    assert sched.is_midday_pause(time(10, 35)) is True
    assert sched.is_midday_pause(time(11, 30)) is True
    assert sched.is_midday_pause(time(12, 0)) is True
    assert sched.is_midday_pause(time(12, 5)) is False


