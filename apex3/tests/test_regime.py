"""Tests for Market Regime Filter (NIFTY 50 OHLC trend & ADX)."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest

from apex3.config import RegimeConfig
from apex3.models import Candle, Quote
from apex3.strategy.regime import MarketRegime, evaluate_market_regime, resample_candles
from apex3.tests.conftest import generate_candles

IST = ZoneInfo("Asia/Kolkata")


def test_regime_bullish_symmetry():
    """Verify bullish regime detection when price > EMA-20, rising slope, strong ADX."""
    config = RegimeConfig(ema_period=10, min_adx=20.0, adx_period=10, ema_slope_lookback=3)
    # Generate strong uptrend candles
    candles = generate_candles(count=40, base_price=20000.0, trend=50.0)
    eval_result = evaluate_market_regime(candles, config)

    assert eval_result.regime == MarketRegime.BULLISH
    assert eval_result.gate.status.value == "PASS"
    assert eval_result.ema_slope_val > 0
    assert eval_result.current_close > eval_result.ema_20
    assert eval_result.adx_val >= 20.0


def test_regime_bearish_symmetry():
    """Verify bearish regime detection when price < EMA-20, falling slope, strong ADX."""
    config = RegimeConfig(ema_period=10, min_adx=20.0, adx_period=10, ema_slope_lookback=3)
    # Generate strong downtrend candles
    candles = generate_candles(count=40, base_price=20000.0, trend=-50.0)
    eval_result = evaluate_market_regime(candles, config)

    assert eval_result.regime == MarketRegime.BEARISH
    assert eval_result.gate.status.value == "PASS"
    assert eval_result.ema_slope_val < 0
    assert eval_result.current_close < eval_result.ema_20
    assert eval_result.adx_val >= 20.0


def test_regime_neutral_on_insufficient_data():
    """Verify regime fails closed to NEUTRAL when bars are insufficient."""
    config = RegimeConfig(ema_period=20, min_adx=22.0, adx_period=14)
    candles = generate_candles(count=10, base_price=20000.0, trend=10.0)
    eval_result = evaluate_market_regime(candles, config)

    assert eval_result.regime == MarketRegime.NEUTRAL
    assert eval_result.gate.status.value == "FAIL"
    assert "Insufficient completed" in eval_result.gate.reason


def test_regime_fails_on_stale_quote():
    """Verify regime fails closed when quote is stale."""
    config = RegimeConfig(ema_period=10, min_adx=20.0, adx_period=10)
    candles = generate_candles(count=40, base_price=20000.0, trend=50.0)
    stale_quote = Quote(
        symbol="NIFTY 50",
        exchange="NSE",
        last_price=21000.0,
        bid=20999.0,
        ask=21001.0,
        volume=100000,
        timestamp=datetime.now(IST) - timedelta(seconds=10),
        is_fresh=False,
    )
    eval_result = evaluate_market_regime(candles, config, benchmark_quote=stale_quote)
    assert eval_result.regime == MarketRegime.NEUTRAL
    assert "stale" in eval_result.gate.reason.lower()


def test_regime_15m_resampling_no_lookahead():
    """Verify 5m candles aggregate cleanly into 15m NSE buckets and drive evaluate_market_regime."""
    t0 = datetime(2026, 12, 17, 9, 15, tzinfo=IST)
    bars_5m = [
        Candle(t0 + timedelta(minutes=5 * i), 25000.0 + i * 10, 25015.0 + i * 10, 24995.0 + i * 10, 25008.0 + i * 10, 1000, True)
        for i in range(6)
    ]
    bars_15m = resample_candles(bars_5m, 15)
    assert len(bars_15m) == 2
    assert bars_15m[0].open == 25000.0
    assert bars_15m[0].high == 25035.0
    assert bars_15m[0].low == 24995.0
    assert bars_15m[0].close == 25028.0
    assert bars_15m[0].volume == 3000
    assert bars_15m[1].timestamp == t0 + timedelta(minutes=15)

    # Strong uptrend across 120 5m bars -> 40 15m bars -> BULLISH
    cfg_15m = RegimeConfig(ema_period=10, min_adx=19.0, adx_period=10, ema_slope_lookback=3, regime_timeframe_minutes=15)
    trend_5m = generate_candles(count=120, base_price=24000.0, trend=20.0)
    res = evaluate_market_regime(trend_5m, cfg_15m)
    assert res.regime == MarketRegime.BULLISH

