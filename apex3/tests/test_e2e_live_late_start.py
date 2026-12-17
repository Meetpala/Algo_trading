"""End-to-end integration tests for late-start 09:50 IST recovery, full order lifecycle, and runtime Angel+Kite hybrid flow."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from apex3.broker.angel_data_provider import AngelDataProvider
from apex3.broker.hybrid_adapter import HybridBrokerAdapter
from apex3.broker.kite_adapter import KiteAdapter
from apex3.config import load_config
from apex3.journal.sqlite_journal import Journal
from apex3.models import (
    Candle,
    Decision,
    OrderStatus,
    OrderType,
    Product,
    Side,
)
from apex3.reconciliation.state_machine import PositionPhase
from apex3.strategy.engine import StrategyEngine

IST = ZoneInfo("Asia/Kolkata")


def _build_session_candles(day: datetime, base_px: float, is_bench: bool = False):
    candles = []
    # 50 prior session warmup bars with strong upward trend
    prev_day = (day - timedelta(days=1)).replace(hour=9, minute=15, second=0, microsecond=0)
    for i in range(50):
        px = base_px - 30.0 + (i * (1.2 if is_bench else 0.6))
        candles.append(
            Candle(
                timestamp=prev_day + timedelta(minutes=5 * i),
                open=px,
                high=px + (5.0 if is_bench else 2.2),
                low=px - (4.0 if is_bench else 2.0),
                close=px + (1.0 if is_bench else 0.5),
                volume=15000,
                is_complete=True,
            )
        )

    # Today's bars from 09:15 up to 09:50 (7 completed bars: 09:15, 09:20, 09:25, 09:30, 09:35, 09:40, 09:45)
    t0 = day.replace(hour=9, minute=15, second=0, microsecond=0)
    for i in range(7):
        ts = t0 + timedelta(minutes=5 * i)
        if is_bench:
            px = base_px + i * 12.0
            candles.append(
                Candle(
                    timestamp=ts,
                    open=px,
                    high=px + 16.0,
                    low=px - 4.0,
                    close=px + 11.0,
                    volume=20000,
                    is_complete=True,
                )
            )
        else:
            if i < 3:
                # 09:15-09:30 Opening Range: 2000.0 to 2012.0 (bar 0 hits 2000.0, bar 2 stays >= 2007.0)
                candles.append(
                    Candle(
                        timestamp=ts,
                        open=2002.0 + i * 2.5,
                        high=2012.0,
                        low=2000.0 if i == 0 else 2007.5,
                        close=2006.0 + i * 2.0,
                        volume=18000,
                        is_complete=True,
                    )
                )
            elif i < 6:
                # 09:30-09:45 tight consolidation near OR high (low 2007.5 so Swing Low - 1.5*ATR ~ 0.70%-0.80% R)
                candles.append(
                    Candle(
                        timestamp=ts,
                        open=2008.5,
                        high=2011.5,
                        low=2007.5,
                        close=2010.0,
                        volume=16000,
                        is_complete=True,
                    )
                )
            else:
                # 09:45-09:50 bar breaks out cleanly above 2012.0 with high volume & strong CLV
                candles.append(
                    Candle(
                        timestamp=ts,
                        open=2010.5,
                        high=2016.5,
                        low=2009.0,
                        close=2016.0,
                        volume=65000,
                        is_complete=True,
                    )
                )
    return candles


def test_late_start_0950_standby_no_spam_then_full_hybrid_e2e_lifecycle(tmp_path, monkeypatch):
    """Verify:
    1. Before morning login, engine does NOT spam Angel historical APIs on every tick.
    2. Turning on / logging in at 09:50 IST automatically runs late-start backfill, reconstructs 09:15-09:30 OR,
       fetches live Zerodha balance (Rs. 20,000 -> 1 slot), places LIMIT entry + SL protection, moves stop at +1.60R,
       cancels SL before placing target exit at +2.0R, and reconciles cleanly to CLOSED.
    """
    monkeypatch.setattr("apex3.broker.kite_adapter.is_nse_market_hours", lambda *a, **k: True)
    cfg = load_config()
    object.__setattr__(cfg.regime, "regime_timeframe_minutes", 5)  # 50-bar synthetic fixture uses 5m regime
    object.__setattr__(cfg, "mode", "live")
    object.__setattr__(cfg.secrets, "live_trading_enabled", True)
    object.__setattr__(cfg.secrets, "static_ip_configured", True)
    object.__setattr__(cfg.secrets, "sebi_compliance_acknowledged", True)

    t_0950 = datetime(2026, 12, 4, 9, 50, 15, tzinfo=IST)
    bench_candles = _build_session_candles(t_0950, 25500.0, is_bench=True)
    trent_candles = _build_session_candles(t_0950, 2000.0, is_bench=False)

    mock_angel = MagicMock(spec=AngelDataProvider)
    mock_angel.is_session_valid.return_value = True
    mock_angel.get_historical.side_effect = lambda symbol, interval, from_dt=None, to_dt=None, exchange="NSE": (
        bench_candles if "NIFTY" in symbol.upper() or "NSEI" in symbol.upper() else (trent_candles if symbol == "TRENT" else [])
    )

    live_ltp = {"TRENT": 2016.0}
    t_quote = datetime(2026, 12, 4, 9, 45, 0, tzinfo=IST)
    def make_batch(syms, exchange="NSE"):
        from apex3.models import Quote
        out = {}
        for s in syms:
            if "NIFTY" in s.upper() or "NSEI" in s.upper():
                out[s] = Quote(symbol=s, exchange=exchange, last_price=25610.0, bid=0.0, ask=0.0, volume=100000, timestamp=t_quote, is_fresh=True)
            elif s == "TRENT":
                px = live_ltp["TRENT"]
                out[s] = Quote(symbol="TRENT", exchange=exchange, last_price=px, bid=px - 0.1, ask=px + 0.1, volume=150000, timestamp=t_quote, is_fresh=True)
            else:
                out[s] = Quote(symbol=s, exchange=exchange, last_price=0.0, bid=0.0, ask=0.0, volume=0, timestamp=t_quote, is_fresh=False)
        return out

    mock_angel.get_quotes_batch.side_effect = make_batch
    mock_angel.get_quote.side_effect = lambda symbol, exchange="NSE": make_batch([symbol], exchange)[symbol]
    mock_angel.get_instrument_info.side_effect = lambda symbol, exchange="NSE": (
        cfg and __import__("apex3.models", fromlist=["InstrumentInfo"]).InstrumentInfo(
            symbol=symbol, exchange=exchange, tick_size=0.05, lot_size=1, upper_circuit=2217.0, lower_circuit=1815.0, mis_available=True
        )
    )

    kite_adapter = KiteAdapter(api_key="k", access_token="expired_tok", live_enabled=True)
    kite_adapter._kite = MagicMock()
    kite_adapter._kite.profile.side_effect = Exception("Incorrect `api_key` or `access_token`.")
    kite_adapter._kite.instruments.return_value = [
        {"tradingsymbol": "TRENT", "exchange": "NSE", "segment": "NSE", "instrument_type": "EQ", "tick_size": 0.05, "lot_size": 1, "instrument_token": 1964}
    ]
    kite_adapter._kite.quote.side_effect = Exception("Insufficient permission for that call")
    kite_adapter._kite.order_margins.return_value = [{"total": 500.0}, {"total": 500.0}]
    kite_adapter._kite.margins.return_value = {
        "net": 20000.0,
        "available": {"live_balance": 20000.0, "collateral": 0.0},
        "utilised": {"debits": 0.0},
    }

    orders_db = {}
    positions_db = []
    trades_db = []
    seq = {"n": 0}

    def kite_place_order(**kwargs):
        seq["n"] += 1
        oid = f"KITE_{seq['n']}"
        ot = kwargs["order_type"]
        qty = kwargs["quantity"]
        px = kwargs["price"]
        trig = kwargs.get("trigger_price")
        sym = kwargs["tradingsymbol"]
        side = kwargs["transaction_type"]
        tag = kwargs.get("tag", "")
        if ot == "LIMIT":
            status = "COMPLETE"
            filled = qty
            pending = 0
            avg = px
            if side == "BUY" and len(positions_db) == 0:
                positions_db.append({"tradingsymbol": sym, "product": "MIS", "quantity": qty, "average_price": px, "last_price": px, "unrealised": 0.0, "realised": 0.0})
                trades_db.append({"tradingsymbol": sym, "transaction_type": "BUY", "quantity": qty, "average_price": px, "product": "MIS", "order_id": oid, "tag": tag})
            elif side == "SELL" and positions_db:
                positions_db.clear()
                trades_db.append({"tradingsymbol": sym, "transaction_type": "SELL", "quantity": qty, "average_price": px, "product": "MIS", "order_id": oid, "tag": tag})
        else:
            status = "TRIGGER PENDING"
            filled = 0
            pending = qty
            avg = 0.0
        orders_db[oid] = {
            "order_id": oid,
            "tradingsymbol": sym,
            "exchange": kwargs["exchange"],
            "transaction_type": side,
            "quantity": qty,
            "product": kwargs["product"],
            "order_type": ot,
            "price": px,
            "trigger_price": trig or 0.0,
            "status": status,
            "filled_quantity": filled,
            "pending_quantity": pending,
            "average_price": avg,
            "tag": tag,
            "order_timestamp": t_0950,
            "status_message": "",
        }
        return oid

    def kite_modify_order(**kwargs):
        oid = kwargs["order_id"]
        if oid in orders_db:
            if "price" in kwargs and kwargs["price"] is not None:
                orders_db[oid]["price"] = kwargs["price"]
            if "trigger_price" in kwargs and kwargs["trigger_price"] is not None:
                orders_db[oid]["trigger_price"] = kwargs["trigger_price"]
        return oid

    def kite_cancel_order(**kwargs):
        oid = kwargs["order_id"]
        if oid in orders_db:
            orders_db[oid]["status"] = "CANCELLED"
            orders_db[oid]["pending_quantity"] = 0
        return oid

    kite_adapter._kite.place_order.side_effect = kite_place_order
    kite_adapter._kite.modify_order.side_effect = kite_modify_order
    kite_adapter._kite.cancel_order.side_effect = kite_cancel_order
    kite_adapter._kite.order_history.side_effect = lambda oid: [orders_db[oid]]
    kite_adapter._kite.orders.side_effect = lambda: list(orders_db.values())
    kite_adapter._kite.positions.side_effect = lambda: {"net": list(positions_db)}
    kite_adapter._kite.trades.side_effect = lambda: list(trades_db)

    hybrid = HybridBrokerAdapter(data_provider=mock_angel, execution_broker=kite_adapter)
    journal = Journal(db_path=str(tmp_path / "e2e.db"))
    engine = StrategyEngine(config=cfg, broker=hybrid, journal=journal)
    engine.set_manual_symbols(["TRENT"])

    # Step 1: Before morning login (access_token empty), engine is halted & does NOT call Angel get_historical!
    dec_standby = engine.evaluate_step(t_0950)
    assert dec_standby[0].decision == Decision.HALT
    assert "BROKER_SESSION_INVALID" in dec_standby[0].reason_codes
    assert mock_angel.get_historical.call_count == 0

    # Step 2: Operator logs in at 09:50 IST -> token active, evaluate_step runs automatic late-start backfill & enters TRENT!
    kite_adapter._access_token = "live_token_today"
    kite_adapter._kite.profile.side_effect = None
    kite_adapter._kite.profile.return_value = {"user_id": "TESTUSER"}

    dec_entry = engine.evaluate_step(t_0950)
    assert engine.latest_effective_max_slots == 1  # Rs. 20,000 -> 1 concurrent slot
    assert engine.opening_ranges["TRENT"].is_complete is True
    assert engine.opening_ranges["TRENT"].high == 2012.0
    assert engine.opening_ranges["TRENT"].low == 2000.0
    assert any(d.decision == Decision.PROPOSED_LONG and d.symbol == "TRENT" for d in dec_entry), f"Decisions: {[(d.decision, d.reason_codes, d.explanation) for d in dec_entry]}"

    pos = engine.state_machine.positions["TRENT"]
    assert pos.phase == PositionPhase.OPEN_PROTECTED
    assert pos.quantity > 0
    assert orders_db[pos.entry_order_id]["order_type"] == "LIMIT"
    assert orders_db[pos.protective_order_id]["order_type"] == "SL"
    assert orders_db[pos.protective_order_id]["status"] == "TRIGGER PENDING"

    # Step 3: Price hits +1.65R -> one-time fee-lock moves SL past entry cleanly!
    live_ltp["TRENT"] = pos.average_entry + (1.65 * pos.r_value)
    dec_lock = engine.evaluate_step(t_0950 + timedelta(minutes=20))
    assert any("FEE_PROTECTED_BREAKEVEN_STEP" in d.reason_codes for d in dec_lock)
    assert pos.fee_lock_applied is True
    assert pos.current_stop_price > pos.average_entry

    # Step 4: Price hits 2.0R Target -> cancels resting SL first, places LIMIT exit, and closes flat!
    live_ltp["TRENT"] = pos.target_price + 0.50
    dec_exit = engine.evaluate_step(t_0950 + timedelta(minutes=45))
    assert any(d.decision == Decision.EXIT and "TARGET_HIT" in d.reason_codes for d in dec_exit)
    assert orders_db[pos.protective_order_id]["status"] == "CANCELLED"
    assert orders_db[pos.exit_order_id]["order_type"] == "LIMIT"
    assert orders_db[pos.exit_order_id]["status"] == "COMPLETE"
    assert pos.phase == PositionPhase.CLOSED
    assert pos.quantity == 0
    assert len(positions_db) == 0
