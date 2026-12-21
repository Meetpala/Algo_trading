"""APEX-3 Position Sizing and Equal Allocation Module.

Calculates share quantity based on:
1. Usable equity margin after safety reserve (M)
2. Live leverage ceiling (L = min(MAX_LEVERAGE, order_leverage))
3. Equal notional allocation across ONLY qualified candidates (N)
   B = M * L / N
4. Per-trade rupee risk budget (RISK = equity * risk_per_trade_pct)
   Q_risk = floor(RISK / (abs(E - S) + C))
5. Broker-reported exact order margin limits:
   Q = min(Q_notional, Q_risk, broker_margin_quantity_limit)

CRITICAL RULES:
- 4x is a ceiling, never assumed.
- If live leverage < min_accepted_leverage, symbol is skipped.
- Never force investment of all capital.
- Do not double-count utilised margin or treat collateral as unrestricted cash.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from apex3.config import LimitsConfig, RiskConfig
from apex3.models import (
    GateResult,
    GateStatus,
    InstrumentInfo,
    MarginInfo,
    OrderMarginEstimate,
    Side,
)


@dataclass(frozen=True)
class SizingResult:
    """Result of position sizing calculation for a symbol."""
    symbol: str
    quantity: int
    is_valid: bool
    side: Side
    entry_price: float
    stop_price: float
    per_share_risk: float
    notional_value: float
    trade_risk_rupees: float
    usable_margin: float
    per_symbol_budget: float
    effective_leverage: float
    q_notional: int
    q_risk: int
    q_margin: int
    gate: GateResult
    rejection_code: str = ""
    rejection_reason: str = ""


def compute_usable_margin(margin_info: MarginInfo, safety_reserve_pct: float = 5.0) -> float:
    """Compute usable free-cash margin after the safety reserve.

    Uses equity_available (actual free cash in the account) so that when another
    bot or manual trade has consumed margin, this returns 0 and the sizer correctly
    blocks a new entry.  It does NOT use net_value (total equity) because that figure
    includes capital locked in open positions and would allow double-deployment.

    Args:
        margin_info: Broker-reported MarginInfo.
        safety_reserve_pct: Percentage buffer to hold back (e.g. 5%).

    Returns:
        Usable free-cash margin in Rupees (>= 0.0).
    """
    available = max(0.0, float(margin_info.equity_available)
                    if isinstance(margin_info.equity_available, (int, float))
                    and not isinstance(margin_info.equity_available, bool)
                    else 0.0)
    reserve = available * (safety_reserve_pct / 100.0)
    return max(0.0, available - reserve)


# ---------------------------------------------------------------------------
# Runtime trading capital - single source of truth
# ---------------------------------------------------------------------------

CAPITAL_SOURCE_BROKER = "broker"
CAPITAL_SOURCE_CONFIG_OVERRIDE = "config_override"

CAPITAL_FIELD_BROKER = "margins(segment='equity').available.live_balance (net available cash)"
CAPITAL_FIELD_OVERRIDE = "account.capital_override_inr (config.yaml)"


@dataclass(frozen=True)
class TradingCapital:
    """The rupee capital the sizer may deploy, and where that number came from.

    ``equity_inr`` is the whole trading capital: both the per-trade risk budget and
    the leveraged slot budget are derived from it, so Rs. 21,000 trades as 21,000.

    There is deliberately no fallback value. When the broker read fails, ``ok`` is
    False and callers must refuse to size a new position instead of guessing.
    """
    equity_inr: float
    source: str
    field: str
    read_at: Optional[datetime]
    ok: bool
    reason_code: str = ""
    reason: str = ""

    def describe(self) -> str:
        """One-line audit description: what was read, when, and from which field."""
        stamp = self.read_at.isoformat() if self.read_at else "unknown time"
        if self.ok:
            return f"Rs. {self.equity_inr:,.2f} from {self.source} [{self.field}] read at {stamp}"
        return f"unavailable from {self.source} [{self.field}]: {self.reason}"


def resolve_trading_capital(
    margin_info: Optional[MarginInfo],
    override_inr: Optional[float] = None,
    now: Optional[datetime] = None,
    source: str = CAPITAL_SOURCE_BROKER,
) -> TradingCapital:
    """Resolve this cycle's trading capital. No hardcoded fallback, ever.

    Precedence (documented in README, section "Trading capital"):
      1. ``account.capital_source: "config_override"`` with a positive
         ``account.capital_override_inr`` -> that fixed rupee amount. Off by default.
      2. Otherwise the broker's equity net available cash
         (Kite ``margins(segment="equity")["available"]["live_balance"]``), re-read
         every strategy loop. This is cash the account actually holds, not the
         margin Kite would lend: sizing off borrowed margin multiplies exposure.

    A failed or empty read returns ``ok=False`` with a reason code so the engine can
    block new entries and log why, rather than silently substituting a number.
    """
    if source == CAPITAL_SOURCE_CONFIG_OVERRIDE:
        if (
            override_inr is None
            or not isinstance(override_inr, (int, float))
            or isinstance(override_inr, bool)
            or float(override_inr) <= 0
        ):
            return TradingCapital(
                equity_inr=0.0,
                source=CAPITAL_SOURCE_CONFIG_OVERRIDE,
                field=CAPITAL_FIELD_OVERRIDE,
                read_at=now,
                ok=False,
                reason_code="CAPITAL_OVERRIDE_MISSING",
                reason="capital_source is config_override but account.capital_override_inr is unset or <= 0",
            )
        return TradingCapital(
            equity_inr=float(override_inr),
            source=CAPITAL_SOURCE_CONFIG_OVERRIDE,
            field=CAPITAL_FIELD_OVERRIDE,
            read_at=now,
            ok=True,
        )

    if margin_info is None:
        return TradingCapital(
            equity_inr=0.0,
            source=CAPITAL_SOURCE_BROKER,
            field=CAPITAL_FIELD_BROKER,
            read_at=now,
            ok=False,
            reason_code="CAPITAL_READ_FAILED",
            reason="broker returned no margin snapshot for this cycle",
        )

    raw_available = getattr(margin_info, "equity_available", None)
    if not isinstance(raw_available, (int, float)) or isinstance(raw_available, bool):
        return TradingCapital(
            equity_inr=0.0,
            source=CAPITAL_SOURCE_BROKER,
            field=CAPITAL_FIELD_BROKER,
            read_at=now,
            ok=False,
            reason_code="CAPITAL_READ_FAILED",
            reason="broker margin snapshot has no numeric equity_available field",
        )

    equity = float(raw_available)
    if equity <= 0:
        return TradingCapital(
            equity_inr=0.0,
            source=CAPITAL_SOURCE_BROKER,
            field=CAPITAL_FIELD_BROKER,
            read_at=now,
            ok=False,
            reason_code="CAPITAL_UNAVAILABLE",
            reason=f"net available cash is Rs. {equity:,.2f}; nothing to size from",
        )

    return TradingCapital(
        equity_inr=equity,
        source=CAPITAL_SOURCE_BROKER,
        field=CAPITAL_FIELD_BROKER,
        read_at=now,
        ok=True,
    )


def calculate_zerodha_intraday_charges(buy_price: float, sell_price: float, quantity: int) -> float:
    """
    Exact NSE + Zerodha MIS statutory fee calculator:
    - Brokerage: 0.03% or ₹20 per order (whichever is lower)
    - STT: 0.025% on sell turnover
    - NSE Exchange Turnover: 0.00318% on total turnover (matches audited spec)
    - SEBI Fee: 0.0001% (₹10/Crore) on total turnover
    - Stamp Duty: 0.003% on buy turnover
    - GST: 18% on (Brokerage + NSE Turnover + SEBI Fee)
    """
    if quantity <= 0:
        return 0.0

    buy_turnover = buy_price * quantity
    sell_turnover = sell_price * quantity
    total_turnover = buy_turnover + sell_turnover

    brok_buy = min(20.0, buy_turnover * 0.0003)
    brok_sell = min(20.0, sell_turnover * 0.0003)
    brokerage = brok_buy + brok_sell

    stt = sell_turnover * 0.00025
    nse_charges = total_turnover * 0.0000318
    sebi_charges = total_turnover * 0.000001
    stamp_duty = buy_turnover * 0.00003
    gst = 0.18 * (brokerage + nse_charges + sebi_charges)

    return round(brokerage + stt + nse_charges + sebi_charges + stamp_duty + gst, 2)


def calculate_mcx_intraday_charges(buy_price: float, sell_price: float, quantity: int) -> float:
    """Exact MCX intraday statutory fee calculator:
    - Brokerage: 0.03% or ₹20 per order per leg (whichever is lower)
    - CTT: 0.01% on sell turnover
    - MCX Exchange Txn: 0.0021% on total turnover
    - SEBI Fee: 0.0001% (₹10/Crore) on total turnover
    - Stamp Duty: 0.002% on buy turnover
    - GST: 18% on (Brokerage + MCX Txn + SEBI Fee)
    """
    if quantity <= 0:
        return 0.0

    buy_turnover = buy_price * quantity
    sell_turnover = sell_price * quantity
    total_turnover = buy_turnover + sell_turnover

    brok_buy = min(20.0, buy_turnover * 0.0003)
    brok_sell = min(20.0, sell_turnover * 0.0003)
    brokerage = brok_buy + brok_sell

    ctt = sell_turnover * 0.0001
    mcx_txn = total_turnover * 0.000021
    sebi_charges = total_turnover * 0.000001
    stamp_duty = buy_turnover * 0.00002
    gst = 0.18 * (brokerage + mcx_txn + sebi_charges)

    return round(brokerage + ctt + mcx_txn + sebi_charges + stamp_duty + gst, 2)


def resolve_dynamic_max_slots(
    equity_base: float,
    configured_max_slots: int = 2,
    min_live_capital_inr: float = 15000.0,
    two_slot_capital_threshold_inr: float = 25000.0,
) -> tuple[bool, int, str]:
    """Resolve minimum-capital eligibility and dynamic concurrent slot count from live equity.

    - Below `min_live_capital_inr` (default Rs. 15,000): new entries blocked (0 slots).
    - `min_live_capital_inr` <= equity < `two_slot_capital_threshold_inr` (e.g. Rs. 20,000):
      trades 1 concurrent slot using runtime equity; subsequent same-day opportunities trade
      sequentially once the active position closes.
    - equity >= `two_slot_capital_threshold_inr` (e.g. Rs. 25,000+): unlocks up to
      `configured_max_slots` concurrent slots.
    """
    if equity_base < min_live_capital_inr:
        return (
            False,
            0,
            f"Live equity Rs. {equity_base:,.2f} is below minimum required Rs. {min_live_capital_inr:,.2f}",
        )

    max_cfg = max(1, int(configured_max_slots))
    if max_cfg == 1 or equity_base < two_slot_capital_threshold_inr:
        return (
            True,
            1,
            f"Dynamic 1-slot allocation active (live equity Rs. {equity_base:,.2f}; 2-slot threshold Rs. {two_slot_capital_threshold_inr:,.2f})",
        )

    return (
        True,
        max_cfg,
        f"Dynamic {max_cfg}-slot allocation active (live equity Rs. {equity_base:,.2f})",
    )


def size_position(
    symbol: str,
    side: Side,
    entry_price: float,
    stop_price: float,
    num_qualified_symbols: int,
    margin_info: MarginInfo,
    instrument: InstrumentInfo,
    limits_config: LimitsConfig,
    risk_config: RiskConfig,
    order_margin_estimate: Optional[OrderMarginEstimate] = None,
    open_positions_count: int = 0,
    trading_capital: Optional[TradingCapital] = None,
) -> SizingResult:
    """Compute exact risk-sized and notional-budgeted quantity for a qualified symbol.

    Args:
        symbol: Candidate symbol
        side: BUY or SELL
        entry_price: Expected entry fill price (E)
        stop_price: Initial structural stop price (S)
        num_qualified_symbols: Total count of symbols passing all signal gates (N <= 3)
        margin_info: Fresh broker equity margin
        instrument: Instrument details (tick size, lot size)
        limits_config: Limits configuration (leverage, safety reserve)
        risk_config: Risk configuration (risk per trade, slippage allowance)
        order_margin_estimate: Optional live margin estimate from Kite for proposed order
        trading_capital: Resolved runtime capital (broker net available cash, or the
                         explicit config override). When supplied it is the base for
                         both the risk budget and the leveraged slot budget, and a
                         failed capital read blocks sizing outright.

    Returns:
        SizingResult with final quantity and all intermediate calculations.
    """
    # 0. Trading capital gate.
    # When the engine supplies a resolved capital read, a failed read must block
    # sizing outright: guessing a capital number is how exposure gets multiplied.
    if trading_capital is not None and not trading_capital.ok:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=0.0,
            notional_value=0.0,
            trade_risk_rupees=0.0,
            usable_margin=0.0,
            per_symbol_budget=0.0,
            effective_leverage=0.0,
            q_notional=0,
            q_risk=0,
            q_margin=0,
            gate=GateResult(
                name="TRADING_CAPITAL",
                status=GateStatus.FAIL,
                reason=f"Trading capital unavailable: {trading_capital.reason}",
                data={"source": trading_capital.source, "field": trading_capital.field},
            ),
            rejection_code=trading_capital.reason_code or "CAPITAL_UNAVAILABLE",
            rejection_reason=trading_capital.reason,
        )

    # 1. Basic Validation
    if entry_price <= 0 or stop_price <= 0:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=0.0,
            notional_value=0.0,
            trade_risk_rupees=0.0,
            usable_margin=0.0,
            per_symbol_budget=0.0,
            effective_leverage=0.0,
            q_notional=0,
            q_risk=0,
            q_margin=0,
            gate=GateResult(
                name="SIZING_VALIDATION",
                status=GateStatus.FAIL,
                reason="Invalid entry or stop price (must be > 0)",
            ),
            rejection_code="INVALID_PRICES",
            rejection_reason="Entry or stop price <= 0",
        )

    # Stop direction validation
    if side == Side.BUY and stop_price >= entry_price:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=0.0,
            notional_value=0.0,
            trade_risk_rupees=0.0,
            usable_margin=0.0,
            per_symbol_budget=0.0,
            effective_leverage=0.0,
            q_notional=0,
            q_risk=0,
            q_margin=0,
            gate=GateResult(
                name="SIZING_VALIDATION",
                status=GateStatus.FAIL,
                reason=f"Long stop ({stop_price:.2f}) must be strictly below entry ({entry_price:.2f})",
            ),
            rejection_code="INVALID_STOP_DIRECTION",
            rejection_reason="Long stop >= entry",
        )
    elif side == Side.SELL and stop_price <= entry_price:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=0.0,
            notional_value=0.0,
            trade_risk_rupees=0.0,
            usable_margin=0.0,
            per_symbol_budget=0.0,
            effective_leverage=0.0,
            q_notional=0,
            q_risk=0,
            q_margin=0,
            gate=GateResult(
                name="SIZING_VALIDATION",
                status=GateStatus.FAIL,
                reason=f"Short stop ({stop_price:.2f}) must be strictly above entry ({entry_price:.2f})",
            ),
            rejection_code="INVALID_STOP_DIRECTION",
            rejection_reason="Short stop <= entry",
        )

    # 2. Usable Margin M
    # With engine-supplied capital, the deployable budget is derived from that capital
    # (capital x (1 - safety reserve)). Without it - backtests and unit tests - the
    # supplied MarginInfo is used, exactly as before.
    reserve_pct = limits_config.safety_reserve_pct / 100.0
    usable_margin = compute_usable_margin(margin_info, limits_config.safety_reserve_pct)
    if trading_capital is not None and trading_capital.ok:
        usable_margin = max(0.0, trading_capital.equity_inr * (1.0 - reserve_pct))
    if usable_margin <= 0:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=0.0,
            notional_value=0.0,
            trade_risk_rupees=0.0,
            usable_margin=usable_margin,
            per_symbol_budget=0.0,
            effective_leverage=0.0,
            q_notional=0,
            q_risk=0,
            q_margin=0,
            gate=GateResult(
                name="MARGIN_AVAILABILITY",
                status=GateStatus.FAIL,
                reason=f"Usable margin is zero or negative ({usable_margin:.2f})",
                data={"available": margin_info.equity_available},
            ),
            rejection_code="INSUFFICIENT_MARGIN",
            rejection_reason="Usable equity margin is zero or negative",
        )

    # 2. Leverage Determination L
    # Broker leverage from live order margin estimate if available
    broker_leverage = limits_config.max_leverage
    if order_margin_estimate is not None and order_margin_estimate.leverage_available > 0:
        broker_leverage = order_margin_estimate.leverage_available

    # Check minimum accepted leverage
    if (broker_leverage + 1e-3) < limits_config.min_accepted_leverage:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=0.0,
            notional_value=0.0,
            trade_risk_rupees=0.0,
            usable_margin=usable_margin,
            per_symbol_budget=0.0,
            effective_leverage=broker_leverage,
            q_notional=0,
            q_risk=0,
            q_margin=0,
            gate=GateResult(
                name="LEVERAGE_CHECK",
                status=GateStatus.FAIL,
                reason=f"Live leverage {broker_leverage:.2f}x < configured minimum {limits_config.min_accepted_leverage:.2f}x",
                data={"broker_leverage": broker_leverage, "min_accepted": limits_config.min_accepted_leverage},
            ),
            rejection_code="LEVERAGE_BELOW_MINIMUM",
            rejection_reason="Broker leverage below minimum accepted leverage",
        )

    effective_leverage = min(limits_config.max_leverage, broker_leverage)

    # 3. Equal Notional Allocation across active/remaining slots
    #
    # Two equity figures serve different purposes:
    #
    #   equity_base  (from net_value)       — total account equity, used ONLY for the
    #                                         1% risk budget (stays constant as positions
    #                                         open and close; reflects overall account size).
    #
    #   usable_margin (from equity_available) — actual free cash available right NOW,
    #                                         used for the leveraged slot budget so we
    #                                         never deploy more than what Zerodha has
    #                                         available (protects against another bot or
    #                                         manual trade having consumed margin).
    #
    # This means:
    #   Rs.15k account  → risk=Rs.150,  slot_budget uses Rs.15k available  → full use ✅
    #   Rs.28k account  → risk=Rs.280,  slot_budget uses Rs.28k available  → full use ✅
    #   Rs.50k account  → risk=Rs.500,  slot_budget uses Rs.50k available  → full use ✅
    #   Rs.0 available  → slot_budget=0 → INSUFFICIENT_MARGIN (another trade used it) ✅
    mult = max(1, int(getattr(instrument, "lot_multiplier", 1) or 1))
    n = max(1, limits_config.max_symbols)

    # equity_base: the rupee capital the risk budget scales with.
    #   - engine-supplied trading capital (broker net available cash) when present, so a
    #     Rs. 21,000 account risks 2% of 21,000, not of a stale configured number;
    #   - otherwise net_value, falling back to equity_available, for backtests/tests.
    if trading_capital is not None and trading_capital.ok:
        equity_base = trading_capital.equity_inr
    else:
        raw_net   = float(margin_info.net_value)        if isinstance(margin_info.net_value,        (int, float)) and not isinstance(margin_info.net_value,        bool) and margin_info.net_value        > 0 else 0.0
        raw_avail = float(margin_info.equity_available) if isinstance(margin_info.equity_available, (int, float)) and not isinstance(margin_info.equity_available, bool) and margin_info.equity_available > 0 else 0.0
        equity_base = raw_net if raw_net > 0 else raw_avail

    # effective_usable: the leveraged slot budget base. With resolved capital this is
    # capital x (1 - reserve); otherwise the free cash from the supplied MarginInfo.
    effective_usable = usable_margin

    if open_positions_count > 0:
        remaining_slots = max(1, n - open_positions_count)
        # Fair-share budget: what this slot *should* get out of the full net equity pool
        fair_slot_budget      = (max(0.0, equity_base * (1.0 - reserve_pct)) * effective_leverage) / n
        # Remaining budget: limited to what's actually free in the account right now
        remaining_slot_budget = (effective_usable * effective_leverage) / remaining_slots
        per_symbol_budget = min(fair_slot_budget, remaining_slot_budget)
    else:
        per_symbol_budget = (effective_usable * effective_leverage) / n

    # Q_notional = floor(B / (E * mult))
    unit_notional = entry_price * mult
    q_notional = math.floor(per_symbol_budget / unit_notional) if unit_notional > 0 else 0

    # 4. Risk per share and Q_risk
    # C = per-share allowance for charges and slippage
    slippage_cost = entry_price * (risk_config.slippage_allowance_pct / 100.0)
    per_share_loss = abs(entry_price - stop_price)
    per_share_risk = per_share_loss + slippage_cost
    per_lot_risk = per_share_risk * mult

    # RISK = Rupee risk budget for this trade
    # Uses net_value (total account equity) so risk scales with account size at any level
    # (Rs.15k -> Rs.150, Rs.28k -> Rs.280, Rs.50k -> Rs.500).
    trade_risk_rupees = equity_base * (risk_config.risk_per_trade_pct / 100.0)

    q_risk = math.floor(trade_risk_rupees / per_lot_risk) if per_lot_risk > 0 else 0

    # 5. Margin Quantity Limit
    # Q_margin: how many shares fit within the actual FREE CASH available right now.
    # Uses usable_margin (equity_available * 0.95) — not net_value — so that when another
    # bot/manual trade has consumed margin, q_margin = 0 and the trade is correctly blocked.
    q_margin = q_notional
    if order_margin_estimate is not None and order_margin_estimate.required_margin > 0:
        margin_per_share = unit_notional / effective_leverage
        if margin_per_share > 0:
            q_margin = math.floor(usable_margin / margin_per_share)

    # Final Quantity: Smallest of Q_notional, Q_risk, Q_margin
    q_raw = min(q_notional, q_risk, q_margin)

    # Round to lot size (equities = 1)
    lot_size = max(1, instrument.lot_size)
    q_final = (q_raw // lot_size) * lot_size

    fee_fn = calculate_mcx_intraday_charges if getattr(instrument, "exchange", "NSE") == "MCX" else calculate_zerodha_intraday_charges

    # Hard Risk Bound: Ensure total realized loss at stop-loss (including Zerodha statutory friction) <= trade_risk_rupees
    if q_final > 0 and getattr(risk_config, "bound_loss_with_charges", True):
        while q_final > 0:
            stop_exit_charges = fee_fn(entry_price, stop_price, q_final * mult)
            total_realized_loss = (q_final * per_lot_risk) + stop_exit_charges
            if total_realized_loss <= trade_risk_rupees:
                break
            q_final -= lot_size

    if q_final <= 0:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=per_share_risk,
            notional_value=0.0,
            trade_risk_rupees=trade_risk_rupees,
            usable_margin=usable_margin,
            per_symbol_budget=per_symbol_budget,
            effective_leverage=effective_leverage,
            q_notional=q_notional,
            q_risk=q_risk,
            q_margin=q_margin,
            gate=GateResult(
                name="SIZING_QUANTITY",
                status=GateStatus.FAIL,
                reason=f"Risk constraints (stop-loss + statutory friction) exceed risk cap ₹{trade_risk_rupees:.2f} even at minimum lot {lot_size}",
                data={"q_notional": q_notional, "q_risk": q_risk, "q_margin": q_margin},
            ),
            rejection_code="EXCEEDED_NET_RISK_CAP",
            rejection_reason=f"Total stop-loss risk with statutory charges exceeds ₹{trade_risk_rupees:.2f}",
        )

    # Gate: Reject trade if Zerodha charges consume > 18% of expected 2.0R gross profit
    target_price = round(entry_price + (2.0 * per_share_loss) if side == Side.BUY else entry_price - (2.0 * per_share_loss), 2)
    est_charges = fee_fn(entry_price, target_price, q_final * mult)
    expected_gross_win = abs(target_price - entry_price) * q_final * mult

    if expected_gross_win <= 0 or (est_charges / expected_gross_win) > 0.18:
        return SizingResult(
            symbol=symbol,
            quantity=0,
            is_valid=False,
            side=side,
            entry_price=entry_price,
            stop_price=stop_price,
            per_share_risk=per_share_risk,
            notional_value=0.0,
            trade_risk_rupees=trade_risk_rupees,
            usable_margin=usable_margin,
            per_symbol_budget=per_symbol_budget,
            effective_leverage=effective_leverage,
            q_notional=q_notional,
            q_risk=q_risk,
            q_margin=q_margin,
            gate=GateResult(
                name="FEE_TO_PROFIT_RATIO",
                status=GateStatus.FAIL,
                reason=f"Estimated charges (₹{est_charges:.2f}) exceed 18% of expected 2.0R gross profit (₹{expected_gross_win:.2f}, {est_charges/expected_gross_win*100:.1f}%)",
                data={"charges": est_charges, "expected_profit": expected_gross_win, "ratio": est_charges / expected_gross_win},
            ),
            rejection_code="EXCEEDED_FEE_TO_PROFIT_LIMIT",
            rejection_reason=f"Charges consume > 18% of expected 2.0R gross profit ({est_charges/expected_gross_win*100:.1f}%)",
        )

    notional_value = q_final * mult * entry_price
    stop_exit_charges = fee_fn(entry_price, stop_price, q_final * mult)
    actual_trade_risk = (q_final * per_lot_risk) + stop_exit_charges

    return SizingResult(
        symbol=symbol,
        quantity=q_final,
        is_valid=True,
        side=side,
        entry_price=entry_price,
        stop_price=stop_price,
        per_share_risk=per_share_risk,
        notional_value=notional_value,
        trade_risk_rupees=actual_trade_risk,
        usable_margin=usable_margin,
        per_symbol_budget=per_symbol_budget,
        effective_leverage=effective_leverage,
        q_notional=q_notional,
        q_risk=q_risk,
        q_margin=q_margin,
        gate=GateResult(
            name="SIZING_QUANTITY",
            status=GateStatus.PASS,
            reason=f"Sized {q_final} shares (Notional: ₹{notional_value:,.2f}, Realized Stop Risk: ₹{actual_trade_risk:,.2f})",
            data={"quantity": q_final, "notional": notional_value, "risk": actual_trade_risk},
        ),
    )


# ---------------------------------------------------------------------------
# High-Profit 2-Slot Sizing & Exact Zerodha Charge Calculation
# ---------------------------------------------------------------------------

@dataclass
class PositionSizeResult:
    quantity: int
    notional_exposure: float
    margin_required: float
    planned_risk_inr: float
    estimated_roundtrip_charges_inr: float


def fetch_zerodha_margin_snapshot(kite_client, fallback_capital: float) -> tuple[float, float]:
    """Fetch (available_cash, total_equity) from Zerodha Kite Connect equity margins.

    Returns the most favourable non-zero value so that:
      - Rs.15,000 available -> uses Rs.15,000 fully (not some lower internal figure)
      - Rs.28,000 available -> uses Rs.28,000 fully
      - Rs.50,000 available -> uses Rs.50,000 fully
    When kite_client is None the caller is a backtest harness with no broker to ask,
    so the seeded capital is used. When a live client is supplied and the read fails,
    both figures come back 0.0: a failed live read must never turn into a hardcoded
    rupee amount, because sizing would then trade a guess.
    """
    if kite_client is None:
        return fallback_capital, fallback_capital
    try:
        margins = kite_client.margins(segment="equity")
        avail_data = margins.get("available", {}) if isinstance(margins, dict) else {}
        util_data  = margins.get("utilised",  {}) if isinstance(margins, dict) else {}
        live_balance = max(0.0, float(avail_data.get("live_balance", margins.get("net", 0.0))))
        equity_used  = max(0.0, float(util_data.get("debits", 0.0)))
        collateral   = max(0.0, float(avail_data.get("collateral", 0.0)))
        raw_net      = float(margins.get("net", live_balance + equity_used))
        net_equity   = max(raw_net, live_balance + equity_used) if collateral <= 0.0 else max(0.0, live_balance + equity_used)
        # Return (available_cash, best_total_equity)
        # Both can legitimately be 0.0 if the account is empty — do not substitute fallback
        return live_balance, net_equity
    except Exception:
        # A live client that failed to answer is not permission to use a number from
        # config. 0.0 makes every caller refuse to size instead of trading a guess.
        return 0.0, 0.0


def fetch_zerodha_live_capital(kite_client, fallback_capital: float) -> float:
    """Return the live equity to use for sizing.

    When kite returns real data (even 0.0), uses that value — no fallback.
    Falls back to fallback_capital only when kite_client is None or the
    API call itself throws an exception.
    """
    live_balance, total_equity = fetch_zerodha_margin_snapshot(kite_client, fallback_capital)
    # If kite returned both zeros, return 0.0 (account is genuinely empty; do not substitute fallback)
    # If kite returned a positive value in either field, use it
    if live_balance > 0 or total_equity > 0:
        return max(live_balance, total_equity)
    # Both zeros AND kite_client was provided → genuine zero balance; return 0.0
    if kite_client is not None:
        return 0.0
    # kite_client is None → no live data → use fallback
    return fallback_capital


def calculate_position_size(
    entry_price: float,
    risk_per_share: float,
    target_price: float,
    cfg: dict,
    kite_client=None,
    open_positions_count: int = 0,
) -> Optional[PositionSizeResult]:
    """
    Computes controlled quantity Q = min(floor(Risk_Capital / R), floor(Slot_Budget / Entry_Price))
    using runtime Zerodha balance + dynamic slot scaling, and verifies that expected 2.0R
    gross profit covers Zerodha charges within the 18% friction cap.
    """
    if entry_price <= 0 or risk_per_share <= 0:
        return None

    acc_cfg = cfg.get("account", {})
    risk_cfg = cfg.get("risk_management", cfg.get("risk", {}))
    fallback_cap = float(acc_cfg.get("starting_capital", 15000.0))

    live_available, total_equity = fetch_zerodha_margin_snapshot(
        kite_client if acc_cfg.get("fetch_live_zerodha_margin", False) else None,
        fallback_cap,
    )
    # equity_base for risk budget: use net_value (total equity); fall back to live_available
    # slot budget: use live_available (actual free cash) so we cannot over-deploy
    best_equity = total_equity if total_equity > 0 else live_available

    min_cap = float(acc_cfg.get("min_live_capital_inr", 15000.0))
    two_slot_threshold = float(acc_cfg.get("two_slot_capital_threshold_inr", 25000.0))
    configured_slots = int(risk_cfg.get("max_concurrent_positions", 2))

    can_trade, max_slots, _ = resolve_dynamic_max_slots(
        equity_base=best_equity,
        configured_max_slots=configured_slots,
        min_live_capital_inr=min_cap,
        two_slot_capital_threshold_inr=two_slot_threshold,
    )
    if not can_trade or open_positions_count >= max_slots:
        return None

    safety_buffer = float(acc_cfg.get("safety_reserve_buffer_pct", 0.05))
    if safety_buffer > 0.5:
        safety_buffer /= 100.0
    leverage = float(acc_cfg.get("max_intraday_leverage", 4.0))

    # Slot budget: based on live_available (free cash) so we respect what's actually free
    usable_avail = live_available * (1.0 - safety_buffer)
    fair_slot_budget = (usable_avail * leverage) / max(1, max_slots)
    if open_positions_count > 0:
        remaining_slots = max(1, max_slots - open_positions_count)
        slot_budget = min(fair_slot_budget, (usable_avail * leverage) / remaining_slots)
    else:
        slot_budget = fair_slot_budget

    # Risk budget: based on best_equity (net account value) so risk scales with account size
    risk_pct = float(risk_cfg.get("risk_per_trade_pct", 0.0080))
    if risk_pct > 0.1:
        risk_pct /= 100.0
    risk_capital = best_equity * risk_pct

    qty_by_risk = math.floor(risk_capital / risk_per_share)
    qty_by_budget = math.floor(slot_budget / entry_price)
    quantity = min(qty_by_risk, qty_by_budget)

    if quantity < 1:
        return None

    notional = round(quantity * entry_price, 2)
    margin_req = round(notional / leverage, 2)
    planned_risk = round(quantity * risk_per_share, 2)

    est_charges = calculate_zerodha_intraday_charges(entry_price, target_price, quantity)
    expected_gross_win = abs(target_price - entry_price) * quantity

    # Reject trade if Zerodha charges consume > 18% of expected 2.0R gross profit
    if expected_gross_win <= 0 or (est_charges / expected_gross_win) > 0.18:
        return None

    return PositionSizeResult(
        quantity=quantity,
        notional_exposure=notional,
        margin_required=margin_req,
        planned_risk_inr=planned_risk,
        estimated_roundtrip_charges_inr=est_charges,
    )
