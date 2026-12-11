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
