"""Runtime trading capital: the account's own cash is the capital, with no hardcoded fallback.

Covers the cases the operator cares about:
  - Rs. 21,000 / 15,000 / 32,000 available -> the engine sizes on exactly that figure
  - a failed broker read -> new entries are refused with a reason, never guessed
  - a partial fill -> the next loop's capital reflects only the cash actually consumed
  - the opt-in config override, including its precedence and its misconfiguration guard
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from apex3.broker.paper import PaperBroker
from apex3.config import load_config
from apex3.journal.sqlite_journal import Journal
from apex3.models import Decision, InstrumentInfo, MarginInfo, Side
from apex3.strategy.engine import StrategyEngine
from apex3.strategy.sizer import (
    CAPITAL_SOURCE_BROKER,
    CAPITAL_SOURCE_CONFIG_OVERRIDE,
    resolve_trading_capital,
    size_position,
)

IST = ZoneInfo("Asia/Kolkata")
EVAL_AT = datetime(2026, 10, 21, 10, 0, tzinfo=IST)  # Wednesday, inside the entry window


class _NullMarginBroker(PaperBroker):
    """PaperBroker whose margin read fails: returns no snapshot at all."""

    def get_margins(self, segment: str = "equity"):
        return None


def _engine(tmp_path, starting_cash: float, broker_cls=PaperBroker):
    cfg = load_config()
    journal = Journal(db_path=str(tmp_path / "capital.db"))
    broker = broker_cls(initial_margin=starting_cash)
    return StrategyEngine(config=cfg, broker=broker, journal=journal), broker


# ---------------------------------------------------------------------------
# Resolver: the capital figure and its provenance
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cash", [21000.0, 15000.0, 32000.0])
def test_resolver_uses_whole_net_available_cash(cash):
    capital = resolve_trading_capital(MarginInfo(equity_available=cash, equity_used=0.0), now=EVAL_AT)

    assert capital.ok is True
    assert capital.equity_inr == cash
    assert capital.source == CAPITAL_SOURCE_BROKER
    assert "live_balance" in capital.field  # Kite equity net available cash, not lent margin
    assert capital.read_at == EVAL_AT
    assert f"Rs. {cash:,.2f}" in capital.describe()


def test_resolver_ignores_net_value_and_used_margin():
    # Rs. 40,000 of total equity with Rs. 10,000 already blocked in a trade: the capital
    # is the Rs. 30,000 still free, not the larger net_value.
    capital = resolve_trading_capital(
        MarginInfo(equity_available=30000.0, equity_used=10000.0, net_value=40000.0), now=EVAL_AT
    )
    assert capital.ok is True
    assert capital.equity_inr == 30000.0


def test_resolver_failed_read_has_no_fallback():
    capital = resolve_trading_capital(None, now=EVAL_AT)
    assert capital.ok is False
    assert capital.equity_inr == 0.0
    assert capital.reason_code == "CAPITAL_READ_FAILED"
    assert "no margin snapshot" in capital.reason


def test_resolver_empty_account_is_not_tradeable():
    capital = resolve_trading_capital(MarginInfo(equity_available=0.0), now=EVAL_AT)
    assert capital.ok is False
    assert capital.reason_code == "CAPITAL_UNAVAILABLE"


def test_resolver_config_override_wins_only_when_selected():
    broker_read = MarginInfo(equity_available=21000.0)

    # Default source: the broker figure is used even when an override is present.
    default = resolve_trading_capital(broker_read, override_inr=18000.0, now=EVAL_AT)
    assert default.source == CAPITAL_SOURCE_BROKER
    assert default.equity_inr == 21000.0

    # Opt-in override.
    overridden = resolve_trading_capital(
        broker_read, override_inr=18000.0, now=EVAL_AT, source=CAPITAL_SOURCE_CONFIG_OVERRIDE
    )
    assert overridden.ok is True
    assert overridden.equity_inr == 18000.0
    assert overridden.source == CAPITAL_SOURCE_CONFIG_OVERRIDE


def test_resolver_override_selected_but_unset_blocks():
    capital = resolve_trading_capital(
        MarginInfo(equity_available=21000.0), override_inr=None, now=EVAL_AT,
        source=CAPITAL_SOURCE_CONFIG_OVERRIDE,
    )
    assert capital.ok is False
    assert capital.reason_code == "CAPITAL_OVERRIDE_MISSING"


# ---------------------------------------------------------------------------
# Sizing: capital drives both the risk budget and the slot budget
# ---------------------------------------------------------------------------

def _size(capital, entry=400.0, stop=397.2):
    cfg = load_config()
    return size_position(
        symbol="ITC",
        side=Side.BUY,
        entry_price=entry,
        stop_price=stop,
        num_qualified_symbols=1,
        margin_info=MarginInfo(equity_available=capital.equity_inr or 0.0),
        instrument=InstrumentInfo(symbol="ITC", exchange="NSE", tick_size=0.05, lot_size=1),
        limits_config=cfg.limits,
        risk_config=cfg.risk,
        open_positions_count=0,
        trading_capital=capital,
    )


def test_sizing_scales_with_the_capital_read():
    cfg = load_config()
    reserve = 1.0 - cfg.limits.safety_reserve_pct / 100.0
    leverage = cfg.limits.max_leverage
    slots = max(1, cfg.limits.max_symbols)

    for cash in (21000.0, 15000.0, 32000.0):
        capital = resolve_trading_capital(MarginInfo(equity_available=cash), now=EVAL_AT)
        res = _size(capital)
        assert res.usable_margin == pytest.approx(cash * reserve)
        assert res.per_symbol_budget == pytest.approx(cash * reserve * leverage / slots)
        # The rupee risk budget is a percentage of the capital actually in the account.
        assert res.trade_risk_rupees <= cash * (cfg.risk.risk_per_trade_pct / 100.0) + 1e-6


def test_sizing_refuses_when_capital_read_failed():
    capital = resolve_trading_capital(None, now=EVAL_AT)
    res = _size(capital)
    assert res.is_valid is False
    assert res.quantity == 0
    assert res.rejection_code == "CAPITAL_READ_FAILED"
    assert res.gate.name == "TRADING_CAPITAL"


# ---------------------------------------------------------------------------
# Engine: refreshed every loop, blocked on failure, honest after a partial fill
# ---------------------------------------------------------------------------

def test_engine_sizes_on_broker_cash_and_logs_provenance(tmp_path, caplog):
    engine, broker = _engine(tmp_path, 21000.0)

    with caplog.at_level("INFO", logger="apex3.engine"):
        engine.evaluate_step(EVAL_AT)

    assert engine.latest_trading_capital.ok is True
    assert engine.latest_trading_capital.equity_inr == 21000.0
    assert engine.latest_live_equity_inr == 21000.0
    assert engine.latest_effective_max_slots == 1  # Rs. 21,000 is above the 15k floor, below 25k

    logged = "\n".join(r.getMessage() for r in caplog.records if r.name == "apex3.engine")
    assert "Trading capital: Rs. 21,000.00 from broker" in logged
    assert "live_balance" in logged
    assert "read at" in logged


def test_engine_follows_the_balance_when_it_changes(tmp_path):
    engine, broker = _engine(tmp_path, 15000.0)
    engine.evaluate_step(EVAL_AT)
    assert engine.latest_trading_capital.equity_inr == 15000.0
    assert engine.latest_effective_max_slots == 1

    broker._margin_available = 32000.0
    broker._margin_used = 0.0
    engine.evaluate_step(EVAL_AT)
    assert engine.latest_trading_capital.equity_inr == 32000.0
    assert engine.latest_effective_max_slots == 2


def test_engine_blocks_entries_when_the_margin_read_returns_nothing(tmp_path):
    engine, _ = _engine(tmp_path, 21000.0, broker_cls=_NullMarginBroker)
    decisions = engine.evaluate_step(EVAL_AT)

    assert engine.latest_trading_capital.ok is False
    assert engine.latest_trading_capital.reason_code == "CAPITAL_READ_FAILED"
    assert any("CAPITAL_READ_FAILED" in d.reason_codes for d in decisions)
    assert all(d.decision in (Decision.WAIT, Decision.HALT) for d in decisions)


def test_partial_fill_reduces_the_capital_used_next_cycle(tmp_path):
    engine, broker = _engine(tmp_path, 21000.0)
    engine.evaluate_step(EVAL_AT)
    assert engine.latest_trading_capital.equity_inr == 21000.0

    # Simulated partial fill: 10 shares requested at Rs. 400, only 4 filled.
    # MIS blocks notional/4 as margin, so Rs. 400 of cash is consumed, not Rs. 1,000.
    filled_qty, fill_price = 4, 400.0
    margin_consumed = (filled_qty * fill_price) / 4.0
    broker._margin_available = 21000.0 - margin_consumed
    broker._margin_used = margin_consumed

    engine.evaluate_step(EVAL_AT)

    capital = engine.latest_trading_capital
    assert capital.equity_inr == pytest.approx(21000.0 - margin_consumed)
    assert capital.equity_inr == 20600.0
    # And the next sizing decision is based on that reduced figure, not the original 21,000.
    res = _size(capital)
    assert res.usable_margin == pytest.approx(20600.0 * 0.95)
