"""Turning the engine on after the open must rebuild the same session, not skip it.

The contract, checked at four start times against a 09:15 baseline:
- the opening range is rebuilt from the real 09:15-09:30 bars, identical to an on-time start
- the session state and the entry window follow the clock, not the start time
- the backfill is idempotent (running it twice cannot duplicate state)
- starting after the flatten time, or after the close, never opens an entry
"""
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from apex3.broker.hybrid_adapter import HybridBrokerAdapter
from apex3.config import load_config
from apex3.models import Candle
from apex3.strategy.engine import StrategyEngine
from apex3.strategy.schedule import SessionState

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 12, 4, tzinfo=IST)          # a Friday
BASE = 2000.0

# 09:15, 09:20, 09:25 bars: high rises by 0.8 a bar plus 3.0, low is 1.5 under the open.
OR_HIGH = BASE + 2 * 0.8 + 3.0
OR_LOW = BASE - 1.5


def _candles_until(now: datetime) -> list[Candle]:
    """Completed 5m bars: 60 warm-up bars the previous day, then today's from 09:15 to now."""
    out: list[Candle] = []
    prev = (now - timedelta(days=1)).replace(hour=9, minute=15, second=0, microsecond=0)
    for i in range(60):
        px = BASE - 40.0 + i * 0.6
        out.append(Candle(timestamp=prev + timedelta(minutes=5 * i), open=px, high=px + 2.0,
                          low=px - 2.0, close=px + 1.0, volume=20000, is_complete=True))
    t = now.replace(hour=9, minute=15, second=0, microsecond=0)
    i = 0
    while t < now:
        px = BASE + i * 0.8
        out.append(Candle(timestamp=t, open=px, high=px + 3.0, low=px - 1.5,
                          close=px + 2.0, volume=25000, is_complete=True))
        t += timedelta(minutes=5)
        i += 1
    return out


def _engine(at: datetime) -> StrategyEngine:
    cfg = load_config()
    object.__setattr__(cfg, "mode", "live")

    candles = _candles_until(at)

    data = MagicMock()
    data.is_session_valid.return_value = True
    data.get_historical.return_value = candles
    data.get_quote.return_value = MagicMock(is_fresh=True, last_price=BASE + 5.0)
    data.get_session_diagnostics.return_value = {"session_valid": True, "status": "CONNECTED"}

    execution = MagicMock()
    execution.is_session_valid.return_value = True
    execution.get_session_diagnostics.return_value = {"session_valid": True, "status": "CONNECTED"}

    broker = HybridBrokerAdapter(data_provider=data, execution_broker=execution)
    broker.get_historical = MagicMock(return_value=candles)
    broker.get_quote = MagicMock(return_value=MagicMock(is_fresh=True, last_price=BASE + 5.0))

    engine = StrategyEngine(cfg, broker, MagicMock())
    # The broker audit is exercised elsewhere; here the question is what the engine
    # reconstructs from the bars already printed.
    engine.reconciler = MagicMock()
    engine.reconciler.audit_startup_state.return_value = MagicMock(
        is_clean=True, is_flat=True, message="clean",
        unprotected_positions=[], unknown_symbols=[],
    )
    return engine


def _start_at(hour: int, minute: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute, second=5, microsecond=0)


def test_late_start_rebuilds_the_same_opening_range_as_an_on_time_start():
    baseline = _engine(_start_at(9, 31))          # opening range closed, before the entry window
    baseline.reconcile_and_backfill_late_start(_start_at(9, 31))
    base_or = baseline.opening_ranges["TRENT"]
    assert base_or.is_complete is True
    assert (base_or.high, base_or.low) == (OR_HIGH, OR_LOW)

    for hour, minute in ((9, 45), (10, 30), (11, 0), (13, 0)):
        at = _start_at(hour, minute)
        engine = _engine(at)
        result = engine.reconcile_and_backfill_late_start(at)

        or_obj = engine.opening_ranges["TRENT"]
        assert or_obj.is_complete is True, f"{hour:02d}:{minute:02d} opening range not complete"
        assert (or_obj.high, or_obj.low) == (OR_HIGH, OR_LOW), (
            f"{hour:02d}:{minute:02d} rebuilt a different opening range than the 09:15 start"
        )
        assert "TRENT" in result["backfilled_symbols"]
        assert "TRENT" in result["rebuilt_opening_ranges"]
        assert result["is_clean"] is True


def test_late_start_entry_window_follows_the_clock_not_the_start_time():
    for hour, minute, can_enter in ((9, 30, False), (9, 45, True), (10, 30, True),
                                    (11, 0, True), (12, 55, True), (13, 5, False),
                                    (14, 30, False), (15, 40, False)):
        at = _start_at(hour, minute)
        engine = _engine(at)
        engine.reconcile_and_backfill_late_start(at)
        assert engine.scheduler.can_enter(at) is can_enter, f"{hour:02d}:{minute:02d}"


def test_late_start_states_after_flatten_and_after_close():
    after_flatten = _start_at(14, 30)
    engine = _engine(after_flatten)
    engine.reconcile_and_backfill_late_start(after_flatten)
    assert engine.scheduler.get_session_state(after_flatten) == SessionState.FLATTEN
    assert engine.scheduler.can_enter(after_flatten) is False

    after_close = _start_at(15, 40)
    engine = _engine(after_close)
    engine.reconcile_and_backfill_late_start(after_close)
    assert engine.scheduler.get_session_state(after_close) == SessionState.POST_CLOSE
    assert engine.scheduler.can_enter(after_close) is False


def test_late_start_backfill_is_idempotent():
    """A second backfill on the same session must not duplicate or corrupt state."""
    at = _start_at(10, 30)
    engine = _engine(at)
    engine.reconcile_and_backfill_late_start(at)
    first = engine.opening_ranges["TRENT"]
    engine.reconcile_and_backfill_late_start(at)
    second = engine.opening_ranges["TRENT"]
    assert (first.high, first.low, first.candle_count) == (second.high, second.low, second.candle_count)
