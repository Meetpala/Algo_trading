"""Regression tests for defects found in the pre-live audit (December 2026).

Each test pins one behaviour that would have cost money or halted the engine in live trading.
Nothing here contacts a broker.
"""
import threading
from unittest.mock import MagicMock

from apex3.broker.kite_adapter import KiteAdapter
from apex3.journal.sqlite_journal import Journal
from apex3.models import make_broker_tag


def _adapter_with_trades(trades):
    adapter = KiteAdapter(api_key="test_key", access_token="test_tok", live_enabled=True)
    adapter._kite = MagicMock()
    adapter._kite.trades.return_value = trades
    return adapter


def test_kite_trades_are_normalised_for_pnl_accounting():
    """Kite /trades has average_price + transaction_type, never `price`/`side`/`symbol`."""
    adapter = _adapter_with_trades([
        {
            "trade_id": "1", "order_id": "100", "tradingsymbol": "RELIANCE", "exchange": "NSE",
            "transaction_type": "BUY", "product": "MIS", "average_price": 1300.5, "quantity": 40,
            "fill_timestamp": "2026-12-11 09:41:03",
        },
        {
            "trade_id": "2", "order_id": "101", "tradingsymbol": "RELIANCE", "exchange": "NSE",
            "transaction_type": "SELL", "product": "MIS", "average_price": 1313.5, "quantity": 40,
            "fill_timestamp": "2026-12-11 10:12:44",
        },
    ])
    trades = adapter.get_trades()
    assert [t["price"] for t in trades] == [1300.5, 1313.5]
    assert [t["side"] for t in trades] == ["BUY", "SELL"]
    assert all(t["symbol"] == "RELIANCE" and t["quantity"] == 40 for t in trades)
    assert trades[0]["timestamp"] == "2026-12-11 09:41:03"
    # original Kite keys survive
    assert trades[0]["average_price"] == 1300.5 and trades[0]["tradingsymbol"] == "RELIANCE"

    gross = sum((t["price"] if t["side"] == "SELL" else -t["price"]) * t["quantity"] for t in trades)
    assert gross == 520.0


def test_kite_read_cache_collapses_repeat_calls():
    adapter = _adapter_with_trades([])
    adapter.get_trades()
    adapter.get_trades()
    assert adapter._kite.trades.call_count == 1


def test_broker_tag_is_always_kite_safe():
    for symbol in ("M&M", "BAJAJ-AUTO", "RELIANCE", "L&TFH", ""):
        tag = make_broker_tag("APXEQ", symbol, "E0935")
        assert len(tag) <= 20
        assert tag.startswith("APXEQ")
        assert all(ch.isalnum() or ch == "_" for ch in tag)
    assert make_broker_tag("APXEQ", "M&M", "SL") == "APXEQ_MM_SL"


def test_journal_is_usable_from_the_trading_thread(tmp_path):
    """The journal is built on the main thread and written by the engine thread."""
    journal = Journal(db_path=str(tmp_path / "threads.db"))
    journal.log_event("MAIN_THREAD", symbol="TCS")
    errors = []

    def worker():
        try:
            journal.log_event("ENGINE_THREAD", symbol="RELIANCE", data={"k": 1})
            journal.log_warning("TEST_WARNING", "from worker") if _accepts_two(journal) else None
            assert len(journal.get_events()) >= 2
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)
        finally:
            journal.close_thread_connection()

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=10)
    assert not errors, errors
    types = {e["event_type"] for e in journal.get_events()}
    assert {"MAIN_THREAD", "ENGINE_THREAD"} <= types


def _accepts_two(journal) -> bool:
    import inspect
    params = [p for p in inspect.signature(journal.log_warning).parameters.values()
              if p.default is inspect.Parameter.empty]
    return len(params) <= 2


def test_in_memory_journal_is_shared_across_threads():
    journal = Journal(db_path=":memory:")
    errors = []

    def worker():
        try:
            journal.log_event("ENGINE_THREAD")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=10)
    assert not errors, errors
    assert any(e["event_type"] == "ENGINE_THREAD" for e in journal.get_events())


def test_journal_write_failure_never_raises(tmp_path):
    journal = Journal(db_path=str(tmp_path / "closed.db"))
    journal._get_conn().execute("DROP TABLE events")
    assert journal.log_event("AFTER_DROP") is None


# --- shared funds: first come, first served ------------------------------------------------

def _size_with_free_cash(free_cash: float):
    from apex3.config import LimitsConfig, RiskConfig
    from apex3.models import InstrumentInfo, MarginInfo, Side
    from apex3.strategy.sizer import size_position

    return size_position(
        symbol="RELIANCE", side=Side.BUY, entry_price=1300.0, stop_price=1290.0,
        num_qualified_symbols=1,
        # The account is worth Rs 1,00,000; `free_cash` is what the other bots have left unused.
        margin_info=MarginInfo(equity_available=free_cash, equity_used=100000.0 - free_cash, net_value=100000.0),
        instrument=InstrumentInfo(symbol="RELIANCE", tick_size=0.05, lot_size=1),
        limits_config=LimitsConfig(max_symbols=2, max_leverage=4.0, min_accepted_leverage=4.0, safety_reserve_pct=5.0),
        risk_config=RiskConfig(risk_per_trade_pct=1.0, max_combined_open_risk_pct=2.0,
                               daily_loss_limit_pct=2.0, slippage_allowance_pct=0.0),
    )


def test_funds_held_by_another_bot_block_the_entry_without_error():
    """Another bot got there first: no order is sized, and nothing is raised or halted."""
    busy = _size_with_free_cash(0.0)
    assert busy.is_valid is False and busy.quantity == 0
    assert busy.rejection_code == "INSUFFICIENT_MARGIN"


def test_funds_released_by_another_bot_are_usable_on_the_next_signal():
    freed = _size_with_free_cash(100000.0)
    assert freed.is_valid is True and freed.quantity > 0


def test_order_never_exceeds_the_cash_that_is_actually_free():
    """With only part of the pool free, the order is sized to fit inside it (4x MIS leverage)."""
    partial = _size_with_free_cash(8000.0)
    if partial.is_valid:
        assert partial.quantity * 1300.0 / 4.0 <= 8000.0
