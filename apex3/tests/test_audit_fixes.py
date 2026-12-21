"""Tests for the audit fixes: order validation, alerting, config single-source, deploy check.

Each test here fails on the code before its fix and passes after it. Where a fix lives in a
shell script or in boot control flow that cannot be exercised without starting the engine,
the test asserts the specific guard is present and names it, rather than pretending to run it.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from apex3.broker.kite_adapter import KiteAdapter
from apex3.config import load_config
from apex3.journal.sqlite_journal import Journal
from apex3.models import InstrumentInfo, OrderRequest, OrderType, Side

REPO_ROOT = Path(__file__).resolve().parents[2]


# --- item 8 / 14: quantity validation, freeze cap, tick rounding in place_order ----------

def _live_adapter(instrument: InstrumentInfo) -> KiteAdapter:
    adapter = KiteAdapter(api_key="k", access_token="t", live_enabled=True)
    adapter._kite = MagicMock()
    adapter._kite.place_order.return_value = "OID123"
    adapter.get_instrument_info = MagicMock(return_value=instrument)
    adapter._acquire_rate_limit = MagicMock(return_value=True)
    adapter.get_dynamic_variety = MagicMock(return_value="regular")
    adapter._invalidate_read_cache = MagicMock()
    return adapter


def test_place_order_rejects_a_zero_quantity_before_the_exchange():
    adapter = _live_adapter(InstrumentInfo(symbol="TRENT", tick_size=0.05, freeze_quantity=1000))
    request = OrderRequest(symbol="TRENT", side=Side.BUY, quantity=0, order_type=OrderType.LIMIT, price=100.0)

    with pytest.raises(ValueError) as excinfo:
        adapter.place_order(request)

    assert "ORDER_QTY_INVALID" in str(excinfo.value)
    adapter._kite.place_order.assert_not_called()


def test_place_order_caps_at_the_exchange_freeze_quantity():
    adapter = _live_adapter(InstrumentInfo(symbol="TRENT", tick_size=0.05, freeze_quantity=100))
    request = OrderRequest(symbol="TRENT", side=Side.BUY, quantity=500, order_type=OrderType.LIMIT, price=100.0)

    with pytest.raises(ValueError) as excinfo:
        adapter.place_order(request)

    assert "ORDER_QTY_FREEZE_EXCEEDED" in str(excinfo.value)
    adapter._kite.place_order.assert_not_called()


def test_place_order_rounds_price_and_trigger_to_the_instrument_tick():
    adapter = _live_adapter(InstrumentInfo(symbol="TRENT", tick_size=0.05))
    request = OrderRequest(
        symbol="TRENT", side=Side.SELL, quantity=10, order_type=OrderType.SL,
        price=100.03, trigger_price=99.97,
    )

    adapter.place_order(request)

    kwargs = adapter._kite.place_order.call_args.kwargs
    assert kwargs["price"] == pytest.approx(100.05)
    assert kwargs["trigger_price"] == pytest.approx(99.95)


# --- item 10: CRITICAL and EMERGENCY journal events reach the operator -------------------

def test_critical_and_emergency_journal_events_call_the_alert_callback():
    journal = Journal(db_path=":memory:")
    seen: list[tuple[str, str]] = []
    journal.set_alert_callback(lambda severity, code, message: seen.append((severity, code)))

    journal.log_warning(severity="EMERGENCY", code="PROTECTIVE_STOP_UNCONFIRMED", message="x")
    journal.log_warning(severity="CRITICAL", code="BROKER_POSITION_FETCH_FAILED", message="y")
    journal.log_warning(severity="INFO", code="NOISE", message="z")

    assert seen == [("EMERGENCY", "PROTECTIVE_STOP_UNCONFIRMED"), ("CRITICAL", "BROKER_POSITION_FETCH_FAILED")]


def test_a_failing_alert_callback_cannot_break_the_journal():
    journal = Journal(db_path=":memory:")

    def boom(*_args):
        raise RuntimeError("telegram down")

    journal.set_alert_callback(boom)

    assert journal.log_warning(severity="EMERGENCY", code="X", message="y") > 0


# --- item 11: no silently swallowed exceptions -----------------------------------------

def test_no_except_pass_remains_in_the_package():
    offenders = []
    for path in sorted((REPO_ROOT / "apex3").rglob("*.py")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines[:-1]):
            if line.strip() == "except Exception:" and lines[index + 1].strip() == "pass":
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{index + 1}")
    assert offenders == [], f"swallowed exceptions with no log line: {offenders}"


# --- item 12: one source for the session times -----------------------------------------

def test_session_times_have_one_source_and_the_signal_path_sees_them():
    config = load_config()

    assert config.schedule.entry_start == "09:35"
    assert config.schedule.entry_cutoff == "13:00"
    # The signal gate reads raw_dict["schedule"], which must now carry the merged values.
    assert config.raw_dict["schedule"]["entry_start_time"] == config.schedule.entry_start
    assert config.raw_dict["schedule"]["entry_cutoff_time"] == config.schedule.entry_cutoff
    assert "entry_start" not in config.raw_dict["schedule"], "the duplicate definition must be gone"


# --- item 13: the running commit is visible and checked ---------------------------------

def test_health_reports_the_running_commit():
    from apex3.dashboard.app import _git_sha

    assert isinstance(_git_sha(), str) and _git_sha()


def test_deploy_fails_when_the_running_commit_differs():
    script = (REPO_ROOT / "deploy_cloud.sh").read_text(encoding="utf-8")

    assert "DEPLOY VERIFICATION FAILED" in script
    assert 'RUNNING_SHA" != "$DEPLOYED_SHA' in script
    assert "exit 1" in script.split("DEPLOY VERIFICATION FAILED")[1][:400]


def test_dockerfile_records_the_build_commit():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "ARG APEX3_GIT_SHA" in dockerfile
    assert "ENV APEX3_GIT_SHA=${APEX3_GIT_SHA}" in dockerfile


# --- item 5: the instance lock cannot be sidestepped by a different cwd ------------------

def test_default_lock_path_is_absolute_and_beside_the_journal(tmp_path, monkeypatch):
    from apex3.main import default_lock_path

    monkeypatch.delenv("APEX3_LOCK_PATH", raising=False)
    monkeypatch.setenv("APEX3_JOURNAL_PATH", str(tmp_path / "data" / "apex3_journal.db"))

    path = Path(default_lock_path())

    assert path.is_absolute()
    assert path.name == "apex3_engine.lock"
    assert path.parent == (tmp_path / "data")


def test_lock_path_can_be_overridden_explicitly(tmp_path, monkeypatch):
    from apex3.main import default_lock_path

    monkeypatch.setenv("APEX3_LOCK_PATH", str(tmp_path / "custom.lock"))

    assert Path(default_lock_path()) == (tmp_path / "custom.lock").resolve()


# --- item 3 / 17: live boot refusals ----------------------------------------------------

def test_live_boot_refuses_a_stale_calendar():
    source = (REPO_ROOT / "apex3" / "main.py").read_text(encoding="utf-8")

    assert "REFUSING TO START IN LIVE MODE: the exchange holiday calendar is stale" in source
    # the refusal must return before the dashboard and the loop start
    refusal = source.split("REFUSING TO START IN LIVE MODE: the exchange holiday calendar is stale")[1]
    assert "release_instance_lock()" in refusal[:400]


def test_live_boot_refuses_a_locked_dashboard_with_no_token():
    source = (REPO_ROOT / "apex3" / "main.py").read_text(encoding="utf-8")

    assert "dashboard.auth_required is true but no" in source


# --- item 4: adopt a live exit before retrying ------------------------------------------

def _engine_with_orders(orders):
    from unittest.mock import MagicMock as MM

    from apex3.strategy.engine import StrategyEngine

    engine = MM(spec=StrategyEngine)
    engine.broker = MM()
    engine.broker.get_orders.return_value = orders
    engine.session_tag = "APXEQ"
    engine._adopt_live_exit = StrategyEngine._adopt_live_exit.__get__(engine)
    return engine


def test_a_timed_out_but_accepted_exit_is_adopted_instead_of_duplicated():
    from types import SimpleNamespace

    from apex3.models import OrderStatus

    live_exit = SimpleNamespace(order_id="EXIT-1", symbol="TRENT", status=OrderStatus.OPEN, side=Side.SELL, quantity=10)
    engine = _engine_with_orders([live_exit])
    position = type("P", (), {"symbol": "TRENT", "side": Side.BUY, "entry_order_id": "ENTRY-1"})()

    adopted = engine._adopt_live_exit(position)

    assert adopted == "EXIT-1", "a live exit already at the broker must be adopted, not re-placed"


def test_a_rejected_exit_is_not_adopted_so_the_retry_still_runs():
    from types import SimpleNamespace

    from apex3.models import OrderStatus

    rejected = SimpleNamespace(order_id="EXIT-2", symbol="TRENT", status=OrderStatus.REJECTED, side=Side.SELL, quantity=10)
    engine = _engine_with_orders([rejected])
    position = type("P", (), {"symbol": "TRENT", "side": Side.BUY, "entry_order_id": "ENTRY-1"})()

    assert engine._adopt_live_exit(position) == ""


def test_an_order_for_another_symbol_is_never_adopted():
    from types import SimpleNamespace

    from apex3.models import OrderStatus

    other = SimpleNamespace(order_id="EXIT-3", symbol="INFY", status=OrderStatus.OPEN, side=Side.SELL, quantity=10)
    engine = _engine_with_orders([other])
    position = type("P", (), {"symbol": "TRENT", "side": Side.BUY, "entry_order_id": "ENTRY-1"})()

    assert engine._adopt_live_exit(position) == ""


# --- item 2: a protective stop that is placed but not fillable ---------------------------

def _stop_engine(quote, modify_ok: bool = True):
    from apex3.strategy.engine import StrategyEngine

    engine = MagicMock(spec=StrategyEngine)
    engine.broker = MagicMock()
    engine.broker.get_quote.return_value = quote
    engine.broker.modify_order.return_value = modify_ok
    engine.journal = Journal(db_path=":memory:")
    engine.reconciler = MagicMock()
    engine.reconciler._calculate_marketable_exit_price.return_value = 99.30
    for name in ("_classify_resting_stop", "_reprice_stranded_stop", "_ensure_ist"):
        setattr(engine, name, getattr(StrategyEngine, name).__get__(engine))
    return engine


def _long_position_and_stop():
    """A long whose protective SELL SL-L sits at trigger 100.00 / limit 99.50."""
    from types import SimpleNamespace

    from apex3.models import OrderStatus

    pos = SimpleNamespace(symbol="TRENT", side=Side.BUY, current_stop_price=100.0, protective_order_id="SL-1")
    stop = SimpleNamespace(
        status=OrderStatus.OPEN,
        request=OrderRequest(
            symbol="TRENT", side=Side.SELL, quantity=10, order_type=OrderType.SL,
            price=99.50, trigger_price=100.0,
        ),
    )
    return pos, stop


def _print_at(price: float, when=None):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apex3.models import Quote

    return Quote(
        symbol="TRENT",
        exchange="NSE",
        last_price=price,
        bid=price,
        ask=price,
        volume=1000,
        timestamp=when or datetime.now(ZoneInfo("Asia/Kolkata")),
        is_fresh=True,
    )


def test_a_stop_whose_trigger_was_not_crossed_is_never_touched():
    pos, stop = _long_position_and_stop()

    verdict, why = _stop_engine(_print_at(100.60))._classify_resting_stop(pos, stop, _print_at(100.60))

    assert verdict == "NOT_CROSSED", why


def test_a_slow_but_normal_fill_is_told_apart_from_a_gap():
    """Trigger crossed, last trade still at or better than the limit: queued, not stranded."""
    pos, stop = _long_position_and_stop()

    verdict, why = _stop_engine(_print_at(99.70))._classify_resting_stop(pos, stop, _print_at(99.70))

    assert verdict == "SLOW_FILL", why


def test_a_stop_stranded_beyond_its_limit_is_detected_from_the_exchange_print():
    pos, stop = _long_position_and_stop()

    verdict, why = _stop_engine(_print_at(99.10))._classify_resting_stop(pos, stop, _print_at(99.10))

    assert verdict == "GAP", why


def test_a_print_from_another_session_cannot_move_a_stop():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    pos, stop = _long_position_and_stop()
    yesterday = datetime.now(ZoneInfo("Asia/Kolkata")) - timedelta(days=1)

    verdict, _ = _stop_engine(_print_at(99.10, when=yesterday))._classify_resting_stop(
        pos, stop, _print_at(99.10, when=yesterday)
    )

    assert verdict == "UNKNOWN"


def test_a_stranded_stop_is_repriced_without_moving_its_trigger():
    pos, stop = _long_position_and_stop()
    engine = _stop_engine(_print_at(99.10))

    assert engine._reprice_stranded_stop(pos, _print_at(99.10)) is True

    kwargs = engine.broker.modify_order.call_args.kwargs
    assert kwargs["order_id"] == "SL-1"
    assert kwargs["price"] == 99.30
    assert "trigger_price" not in kwargs, "the trigger belongs to the risk plan and must not move"
    assert [e["event_type"] for e in engine.journal.get_events()] == ["STOP_REPRICED_MARKETABLE"]
    assert engine.journal.get_warnings(severity="EMERGENCY") == []


def test_a_failed_reprice_is_the_only_case_that_raises_emergency():
    pos, stop = _long_position_and_stop()
    engine = _stop_engine(_print_at(99.10), modify_ok=False)

    assert engine._reprice_stranded_stop(pos, _print_at(99.10)) is False

    assert [w["code"] for w in engine.journal.get_warnings(severity="EMERGENCY")] == ["STOP_REPRICE_FAILED"]


# --- item 7: a missing 5-minute bar cannot silently shorten the windows ------------------

def _bar_engine():
    from apex3.strategy.engine import StrategyEngine

    engine = MagicMock(spec=StrategyEngine)
    engine.config = load_config()
    engine.journal = Journal(db_path=":memory:")
    for name in (
        "expected_5m_bars_since_open",
        "count_session_5m_bars",
        "missing_bar_shortfall",
        "_missing_bars_decision",
        "_ensure_ist",
    ):
        setattr(engine, name, getattr(StrategyEngine, name).__get__(engine))
    return engine


def test_the_expected_bar_count_follows_the_session_clock():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    engine = _bar_engine()
    ist = ZoneInfo("Asia/Kolkata")

    assert engine.expected_5m_bars_since_open(datetime(2026, 12, 22, 9, 14, tzinfo=ist)) == 0
    assert engine.expected_5m_bars_since_open(datetime(2026, 12, 22, 9, 20, tzinfo=ist)) == 1
    assert engine.expected_5m_bars_since_open(datetime(2026, 12, 22, 9, 44, tzinfo=ist)) == 5
    assert engine.expected_5m_bars_since_open(datetime(2026, 12, 22, 10, 15, tzinfo=ist)) == 12


def test_a_bar_that_never_arrived_is_counted_as_a_shortfall():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from apex3.models import Candle

    ist = ZoneInfo("Asia/Kolkata")
    engine = _bar_engine()
    day = datetime(2026, 12, 22, 9, 15, tzinfo=ist)
    # 09:45 should have 09:15, 09:20, 09:25, 09:30, 09:35 and 09:40; the 09:30 bar never arrived.
    bars = [day + timedelta(minutes=5 * i) for i in range(6) if i != 3]
    candles = [Candle(timestamp=t, open=1.0, high=2.0, low=0.5, close=1.5, volume=10) for t in bars]

    have, expected = engine.missing_bar_shortfall(
        "TRENT", candles, day.date(), datetime(2026, 12, 22, 9, 45, tzinfo=ist)
    )

    assert (have, expected) == (5, 6)


def test_the_forming_bar_and_other_days_are_not_counted_as_present():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from apex3.models import Candle

    ist = ZoneInfo("Asia/Kolkata")
    engine = _bar_engine()
    day = datetime(2026, 12, 22, 9, 15, tzinfo=ist)
    candles = [
        Candle(timestamp=day - timedelta(days=1), open=1, high=2, low=0.5, close=1.5, volume=10),
        Candle(timestamp=day, open=1, high=2, low=0.5, close=1.5, volume=10),
        Candle(timestamp=day + timedelta(minutes=5), open=1, high=2, low=0.5, close=1.5, volume=10, is_complete=False),
    ]

    assert engine.count_session_5m_bars(candles, day.date()) == 1


def test_a_short_bar_count_returns_wait_with_a_missing_bars_code():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apex3.models import Decision

    engine = _bar_engine()

    decision = engine._missing_bars_decision("TRENT", 5, 6, datetime(2026, 12, 22, 9, 45, tzinfo=ZoneInfo("Asia/Kolkata")))

    assert decision.decision == Decision.WAIT
    assert decision.reason_codes == ["MISSING_BARS"]
    assert decision.symbol == "TRENT"


# --- item 9: a circuit-locked position cannot be exited ----------------------------------

def _band_locked_setup(quote):
    from apex3.models import PositionState, Product
    from apex3.reconciliation.reconciler import Reconciler
    from apex3.reconciliation.state_machine import PositionPhase, StateMachine

    journal = Journal(db_path=":memory:")
    broker = MagicMock()
    broker.get_orders.return_value = []
    broker.get_positions.return_value = [
        PositionState(symbol="TRENT", side=Side.BUY, quantity=10, average_entry=100.0, product=Product.MIS)
    ]
    broker.get_instrument_info.return_value = InstrumentInfo(
        symbol="TRENT", exchange="NSE", tick_size=0.05, lot_size=1, lower_circuit=100.0, upper_circuit=121.0
    )
    broker.get_quote.return_value = quote
    sm = StateMachine(session_tag_prefix="APEX3")
    pos = sm.get_or_create_position("TRENT")
    pos.side = Side.BUY
    pos.quantity = 10
    pos.average_entry = 100.0
    pos.current_stop_price = 99.0
    pos.phase = PositionPhase.OPEN_PROTECTED
    reconciler = Reconciler(
        broker=broker, state_machine=sm, journal=journal, session_tag="APEX3", config=load_config()
    )
    return reconciler, broker, journal


def _locked_quote():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apex3.models import Quote

    return Quote(
        symbol="TRENT", exchange="NSE", last_price=100.0, bid=0.0, ask=100.05, volume=1000,
        timestamp=datetime.now(ZoneInfo("Asia/Kolkata")), is_fresh=False, bid_qty=0, ask_qty=9000,
    )


def test_a_price_pinned_at_the_lower_circuit_with_no_bids_is_a_locked_band():
    reconciler, _broker, _journal = _band_locked_setup(_locked_quote())

    locked, reason = reconciler.is_band_locked("TRENT", Side.SELL)

    assert locked is True
    assert "lower circuit" in reason


def test_a_price_at_the_circuit_with_bids_on_the_book_is_not_locked():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apex3.models import Quote

    quote = Quote(
        symbol="TRENT", exchange="NSE", last_price=100.0, bid=100.0, ask=100.05, volume=1000,
        timestamp=datetime.now(ZoneInfo("Asia/Kolkata")), is_fresh=True, bid_qty=1200, ask_qty=900,
    )
    reconciler, _broker, _journal = _band_locked_setup(quote)

    assert reconciler.is_band_locked("TRENT", Side.SELL) == (False, "")


def test_a_locked_band_is_reported_once_and_never_repriced():
    reconciler, broker, journal = _band_locked_setup(_locked_quote())

    first_ok, first_msg = reconciler.execute_flatten_sequence(timeout_sec=0.2)
    second_ok, second_msg = reconciler.execute_flatten_sequence(timeout_sec=0.2)

    assert first_ok is False and second_ok is False
    assert "band locked" in first_msg and "band locked" in second_msg
    broker.modify_order.assert_not_called()
    broker.place_order.assert_not_called()
    assert [w["code"] for w in journal.get_warnings(severity="EMERGENCY")] == ["BAND_LOCKED_NO_EXIT"]


# --- item 6: a split or bonus must not leave a position on the old scale -----------------

def test_a_split_is_detected_from_the_instruments_dump():
    from apex3.reconciliation.corporate_actions import detect_scale_changes, snapshot_from_dump

    baseline = {"TRENT": {"last_price": 3000.0, "lot_size": 1}}
    dump = {
        "TRENT": {"last_price": 1500.0, "lot_size": 1},
        "INFY": {"last_price": 1500.0, "lot_size": 1},
    }

    changes = detect_scale_changes(baseline, snapshot_from_dump(dump, ["TRENT", "INFY"]))

    assert [(c.symbol, c.kind) for c in changes] == [("TRENT", "PRICE_SCALE")]


def test_an_ordinary_session_move_is_not_a_corporate_action():
    from apex3.reconciliation.corporate_actions import detect_scale_changes

    changes = detect_scale_changes(
        {"TRENT": {"last_price": 3000.0, "lot_size": 1}},
        {"TRENT": {"last_price": 3180.0, "lot_size": 1}},
    )

    assert changes == []


def test_a_changed_lot_size_is_a_corporate_action_even_without_a_price_move():
    from apex3.reconciliation.corporate_actions import detect_scale_changes

    changes = detect_scale_changes(
        {"TRENT": {"last_price": 3000.0, "lot_size": 1}},
        {"TRENT": {"last_price": 3000.0, "lot_size": 2}},
    )

    assert [(c.symbol, c.kind) for c in changes] == [("TRENT", "LOT_SCALE")]


def test_an_affected_symbol_is_skipped_and_its_open_position_flattened(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apex3.models import Quote
    from apex3.reconciliation.corporate_actions import write_baseline
    from apex3.reconciliation.state_machine import PositionPhase
    from apex3.strategy.engine import StrategyEngine

    ist = ZoneInfo("Asia/Kolkata")
    baseline_path = tmp_path / "corporate_actions_baseline.json"
    monkeypatch.setenv("APEX3_CORPORATE_ACTIONS_PATH", str(baseline_path))
    write_baseline(baseline_path, {"TRENT": {"last_price": 3000.0, "lot_size": 1}})

    journal = Journal(db_path=str(tmp_path / "ca.db"))
    broker = MagicMock()
    broker.get_instrument_dump.return_value = {"TRENT": {"last_price": 1500.0, "lot_size": 1}}
    broker.get_instrument_info.return_value = InstrumentInfo(
        symbol="TRENT", exchange="NSE", tick_size=0.05, lot_size=1, lower_circuit=1350.0, upper_circuit=1650.0
    )
    broker.get_quote.return_value = Quote(
        symbol="TRENT", exchange="NSE", last_price=1500.0, bid=1499.9, ask=1500.1,
        volume=1000, timestamp=datetime.now(ist), is_fresh=True,
    )
    broker.place_order.return_value = "CA-EXIT-1"

    engine = StrategyEngine(config=load_config(), broker=broker, journal=journal)
    engine.get_active_watchlist = lambda: ["TRENT"]
    pos = engine.state_machine.get_or_create_position("TRENT")
    pos.side = Side.BUY
    pos.quantity = 10
    pos.average_entry = 3000.0
    pos.current_stop_price = 2900.0
    pos.phase = PositionPhase.OPEN_PROTECTED

    changes = engine.refresh_corporate_actions(datetime.now(ist))

    assert [c.symbol for c in changes] == ["TRENT"]
    assert "TRENT" in engine._corporate_action_blocked
    assert pos.phase == PositionPhase.EXITING and pos.exit_order_id == "CA-EXIT-1"
    broker.place_order.assert_called_once()
    assert [w["code"] for w in journal.get_warnings(severity="EMERGENCY")] == ["CORPORATE_ACTION_DETECTED"]
    # Once per session: a second call neither reports the symbol again nor re-flattens it.
    assert engine.refresh_corporate_actions(datetime.now(ist)) == []
    broker.place_order.assert_called_once()


# --- daily loss lock: a restart must not clear a halt earned today -----------------------

def test_a_daily_loss_halt_survives_a_restart(tmp_path):
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    from apex3.strategy.engine import StrategyEngine

    ist = ZoneInfo("Asia/Kolkata")
    db = str(tmp_path / "halt.db")
    config = load_config()

    first = StrategyEngine(config=config, broker=MagicMock(), journal=Journal(db_path=db))
    first.is_paused = True
    first.pause_reason = "DAILY_LOSS_LIMIT_BREACHED"
    first._daily_loss_halt_date = datetime.now(ist).date()
    first.journal.record_daily_halt(first._daily_loss_halt_date, first.pause_reason)

    # Same journal, brand new engine object: what a restart on the same day looks like.
    restarted = StrategyEngine(config=config, broker=MagicMock(), journal=Journal(db_path=db))

    assert restarted.is_paused is True
    assert restarted.pause_reason == "DAILY_LOSS_LIMIT_BREACHED"
    assert restarted._daily_loss_halt_date == datetime.now(ist).date()


def test_a_halt_from_a_previous_day_does_not_carry_into_today(tmp_path):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from apex3.strategy.engine import StrategyEngine

    ist = ZoneInfo("Asia/Kolkata")
    db = str(tmp_path / "halt_old.db")
    journal = Journal(db_path=db)
    journal.record_daily_halt(datetime.now(ist).date() - timedelta(days=1), "DAILY_LOSS_LIMIT_BREACHED")

    restarted = StrategyEngine(config=load_config(), broker=MagicMock(), journal=Journal(db_path=db))

    assert restarted.is_paused is False
    assert restarted.pause_reason == ""
    assert restarted._daily_loss_halt_date is None
