"""Angel One SmartAPI Market Data Provider for APEX-3.

STRICTLY READ-ONLY:
This provider is exclusively designed for streaming real-time quotes, 
5-minute candles, and market depth from Angel One's 100% free SmartAPI.
It does NOT contain or expose any order execution, modification, or cancellation
capabilities. All trading orders are routed exclusively through the execution broker (Zerodha).
"""
from __future__ import annotations
from apex3.diagnostics import swallow

import logging
import os
import time
from collections import deque
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from apex3.broker.rate_limiter import RateLimiter
from apex3.models import Candle, InstrumentInfo, Quote

logger = logging.getLogger(__name__)
try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    from datetime import timezone
    IST = timezone(timedelta(hours=5, minutes=30))

# Static token mapping for top liquid NIFTY candidates (cached for sub-millisecond lookup)
DEFAULT_ANGEL_TOKENS: dict[str, str] = {
    # Audited Elite 10 Institutional Watchlist
    "HINDALCO": "1363",
    "JSWSTEEL": "11723",
    "RELIANCE": "2885",
    "MARUTI": "10999",
    "ITC": "1660",
    "TCS": "11536",
    "SBIN": "3045",
    "TRENT": "1964",
    "KOTAKBANK": "1922",
    "SUNPHARMA": "3351",
    # Tier 2 & Extended Radar Symbols
    "BHARTIARTL": "10604",
    "JIOFIN": "18143",
    "TATASTEEL": "3499",
    "AXISBANK": "5900",
    "TATAPOWER": "3426",
    "BAJAJFINSV": "16675",
    "HEROMOTOCO": "1348",
    "EICHERMOT": "910",
    "HDFCLIFE": "467",
    "INDUSINDBK": "5258",
    "TATAMOTORS": "3456",
    "M&M": "2031",
    "ADANIPORTS": "15083",
    "COALINDIA": "20374",
    "CIPLA": "694",
    "DRREDDY": "881",
    "TITAN": "3506",
    "IDEA": "14366",
    # Benchmark & High Liquidity Proxies
    "NIFTY 50": "99926000",
    "NIFTY": "99926000",
    "NSEI": "99926000",
    "^NSEI": "99926000",
    "INFY": "1594",
    "HDFCBANK": "1333",
    "ICICIBANK": "4963",
    "LT": "11483",
    "BAJFINANCE": "317",
    "HINDUNILVR": "1394",
    "ADANIENT": "25",
    "ULTRACEMCO": "11532",
    "SHRIRAMFIN": "4306",
    "VEDL": "3063",
    "CHOLAFIN": "685",
    "BAJAJ-AUTO": "16669",
    "NESTLEIND": "17963",
    "ONGC": "2475",
    "WIPRO": "3787",
    "TECHM": "13538",
    "HCLTECH": "7229",
    "NTPC": "11630",
    "POWERGRID": "14977",
    "ASIANPAINT": "236",
}


def parse_expiry_date(expiry_val: Any) -> Optional[date]:
    """Parse expiry date from date, datetime, or standard exchange string formats."""
    if expiry_val is None:
        return None
    if isinstance(expiry_val, datetime):
        return expiry_val.date()
    if isinstance(expiry_val, date):
        return expiry_val
    if isinstance(expiry_val, str):
        s = expiry_val.strip()
        for fmt in ("%Y-%m-%d", "%d%b%Y", "%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                pass
    return None


class AngelDataProvider:
    """Read-only market data provider powered by Angel One SmartAPI."""

    def __init__(
        self,
        api_key: str = "",
        client_code: str = "",
        pin: str = "",
        totp_secret: str = "",
        rate_limiter: Optional[RateLimiter] = None,
    ) -> None:
        self.api_key = api_key
        self.client_code = client_code
        self.pin = pin
        self.totp_secret = totp_secret
        self._rate_limiter = rate_limiter

        self._smart_api: Optional[Any] = None
        self._auth_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._token_cache: dict[str, str] = dict(DEFAULT_ANGEL_TOKENS)
        self._circuit_cache: dict[str, tuple[float, float]] = {}
        self._candle_cache: dict[tuple[str, str], tuple[float, int, list[Candle]]] = {}
        self._candle_cache_ttl: float = 300.0
        self._error_backoff: dict[tuple[str, str], float] = {}
        self._last_reauth_mono: float = 0.0
        self._last_session_check_mono: float = 0.0
        self._last_session_valid_cache: bool = False
        self._last_diag_mono: float = 0.0
        self._last_diag_cache: Optional[dict] = None
        # Angel One counts usage per client code: getCandleData is capped per minute
        # (80-120/min depending on the doc revision) and quotes at 5000/hour. Stay under both.
        self._candle_call_times: deque[float] = deque()
        self._candle_calls_per_minute: int = 70
        self._quote_cache: dict[tuple[str, str], tuple[float, Quote]] = {}
        self._quote_cache_ttl: float = 1.0

        if api_key and client_code and pin and totp_secret:
            self.authenticate()

    def authenticate(self, force: bool = False) -> bool:
        """Authenticate with Angel One SmartAPI using TOTP (idempotent with rate-limit backoff)."""
        if self._auth_token and self._smart_api and not force:
            return True
        try:
            from SmartApi import SmartConnect
            import pyotp

            for attempt in range(3):
                try:
                    logger.info("Authenticating with Angel One SmartAPI (Client: %s)...", self.client_code)
                    orig_cwd = os.getcwd()
                    try:
                        test_dir = os.path.join(orig_cwd, "logs", time.strftime("%Y-%m-%d"))
                        os.makedirs(test_dir, exist_ok=True)
                    except Exception:
                        import tempfile
                        os.chdir(tempfile.gettempdir())
                    try:
                        self._smart_api = SmartConnect(api_key=self.api_key)
                    finally:
                        try:
                            os.chdir(orig_cwd)
                        except Exception as exc:
                            swallow(exc, "apex3/broker/angel_data_provider.py")

                    totp_val = pyotp.TOTP(self.totp_secret).now()
                    session_data = self._smart_api.generateSession(self.client_code, self.pin, totp_val)

                    if not session_data or not session_data.get("status"):
                        msg = session_data.get("message", "Unknown error") if session_data else "Empty response"
                        if "exceeding access rate" in str(msg).lower() and attempt < 2:
                            time.sleep(3.0 * (attempt + 1))
                            continue
                        logger.error("Angel One session generation failed: %s", msg)
                        return False

                    data = session_data.get("data", {})
                    self._auth_token = data.get("jwtToken")
                    self._refresh_token = data.get("refreshToken")
                    self._feed_token = self._smart_api.getfeedToken()
                    self._last_session_check_mono = time.monotonic()
                    self._last_session_valid_cache = True
                    logger.info("Angel One SmartAPI authentication SUCCESSFUL! Free market data feed active.")
                    return True
                except Exception as inner_e:
                    if "exceeding access rate" in str(inner_e).lower() and attempt < 2:
                        logger.warning("Angel One login rate-limited (attempt %d/3); retrying in %.1fs...", attempt + 1, 3.0 * (attempt + 1))
                        time.sleep(3.0 * (attempt + 1))
                        continue
                    raise inner_e
            return False
        except ImportError as ie:
            logger.warning("smartapi-python or pyotp import failed (%s). Angel data feed disabled.", ie)
            return False
        except Exception as e:
            logger.error("Failed to connect to Angel One SmartAPI: %s", e)
            return False

    def get_session_diagnostics(self) -> dict:
        """Read-only session diagnostics for Angel One. Never triggers re-authentication.
        Uses 60s cache to avoid SmartAPI rate limits.
        """
        if not self._smart_api or not self._auth_token:
            return {
                "session_valid": False,
                "status": "NOT_AUTHENTICATED",
                "client_code": self.client_code,
                "error": "Not authenticated",
            }
        now_m = time.monotonic()
        if self._last_diag_cache is not None and (now_m - self._last_diag_mono) < 60.0:
            import copy
            return copy.deepcopy(self._last_diag_cache)

        try:
            if hasattr(self._smart_api, "getProfile"):
                prof = self._smart_api.getProfile(self._refresh_token)
                if isinstance(prof, dict) and prof.get("status") is False:
                    res = {
                        "session_valid": False,
                        "status": "SESSION_EXPIRED",
                        "client_code": self.client_code,
                        "error": prof.get("message", "Session expired"),
                    }
                    self._last_diag_mono = now_m
                    self._last_diag_cache = res
                    return res
            res = {
                "session_valid": True,
                "status": "CONNECTED",
                "client_code": self.client_code,
                "error": None,
            }
            self._last_diag_mono = now_m
            self._last_diag_cache = res
            return res
        except Exception as e:
            err_str = str(e)
            if "exceeding access rate" in err_str.lower():
                res = {
                    "session_valid": bool(self._auth_token),
                    "status": "CONNECTED" if self._auth_token else "RATE_LIMITED",
                    "client_code": self.client_code,
                    "error": None if self._auth_token else "Rate limited on profile endpoint",
                }
                self._last_diag_mono = now_m
                self._last_diag_cache = res
                return res

            status = "NETWORK_ERROR" if any(k in err_str.lower() for k in ("connection", "timeout", "reset", "network")) else "ERROR"
            res = {
                "session_valid": False,
                "status": status,
                "client_code": self.client_code,
                "error": err_str[:160],
            }
            self._last_diag_mono = now_m
            self._last_diag_cache = res
            return res

    def is_session_valid(self) -> bool:
        """Verify that Angel One SmartAPI session is active, auto-refreshing via TOTP after daily reset.
        Uses 60s cache to avoid hammering SmartAPI rate limits.
        """
        if not self._smart_api or not self._auth_token:
            if self.api_key and self.client_code and self.pin and self.totp_secret:
                now_m = time.monotonic()
                if now_m - self._last_reauth_mono > 60.0:
                    self._last_reauth_mono = now_m
                    ok = self.authenticate(force=True)
                    self._last_session_check_mono = now_m
                    self._last_session_valid_cache = ok
                    return ok
            return False

        now_m = time.monotonic()
        if (now_m - self._last_session_check_mono) < 60.0:
            return self._last_session_valid_cache

        try:
            if hasattr(self._smart_api, "getProfile"):
                prof = self._smart_api.getProfile(self._refresh_token)
                if isinstance(prof, dict) and prof.get("status") is False:
                    if self.api_key and self.client_code and self.pin and self.totp_secret:
                        if now_m - self._last_reauth_mono > 60.0:
                            logger.info("Angel One daily token expired; auto-refreshing session via TOTP...")
                            self._last_reauth_mono = now_m
                            ok = self.authenticate(force=True)
                            self._last_session_check_mono = now_m
                            self._last_session_valid_cache = ok
                            return ok
                    self._last_session_check_mono = now_m
                    self._last_session_valid_cache = False
                    return False
            self._last_session_check_mono = now_m
            self._last_session_valid_cache = True
            return True
        except Exception as e:
            err_str = str(e)
            if "exceeding access rate" in err_str.lower():
                logger.warning("Angel One rate limit encountered on profile check; retaining valid session token state and backing off for 60s.")
                self._last_session_check_mono = now_m
                self._last_session_valid_cache = bool(self._auth_token)
                return bool(self._auth_token)
            logger.warning("Angel One session validity check failed: %s", e)
            self._last_session_check_mono = now_m
            self._last_session_valid_cache = False
            return False

    # Index aliases the radar or a config edit may use for the same instrument.
    _SYMBOL_ALIASES = {
        "NIFTY": "NIFTY",
        "NIFTY50": "NIFTY",
        "NIFTY 50": "NIFTY",
        "NSEI": "NIFTY",
        "^NSEI": "NIFTY",
        "BANKNIFTY": "BANKNIFTY",
        "NIFTY BANK": "BANKNIFTY",
    }

    def _normalise_symbol(self, symbol: str) -> str:
        """Upper-case, collapse whitespace, drop the -EQ suffix, and fold index aliases."""
        clean = " ".join(str(symbol).replace("-EQ", "").upper().split())
        return self._SYMBOL_ALIASES.get(clean, clean)

    def resolve_token(self, symbol: str, exchange: str = "NSE") -> str:
        """Resolve an Angel One symbol token, including symbols outside the static map.

        Order: alias-normalised cache, then the static map, then a live searchScrip lookup
        that accepts SYMBOL-EQ, SYMBOL, or a single unambiguous match. Fails closed (returns
        "") when nothing resolves, because trading a symbol without a verified token is worse
        than skipping it.
        """
        clean = self._normalise_symbol(symbol)
        if clean in self._token_cache:
            return self._token_cache[clean]
        if clean in self._SYMBOL_ALIASES.values() and clean in DEFAULT_ANGEL_TOKENS:
            self._token_cache[clean] = DEFAULT_ANGEL_TOKENS[clean]
            return self._token_cache[clean]

        if self._smart_api and self._auth_token and hasattr(self._smart_api, "searchScrip"):
            for query in (clean, f"{clean}-EQ"):
                try:
                    res = self._smart_api.searchScrip(exchange, query)
                except Exception as e:
                    logger.debug("Angel One searchScrip(%s) failed for %s: %s", query, clean, e)
                    continue
                if not isinstance(res, dict) or not res.get("status"):
                    continue
                rows = res.get("data")
                if not isinstance(rows, list) or not rows:
                    continue
                wanted = {f"{clean}-EQ", clean}
                exact = [
                    r for r in rows
                    if isinstance(r, dict) and str(r.get("tradingsymbol", "")).upper() in wanted
                ]
                chosen = exact[0] if exact else (rows[0] if len(rows) == 1 else None)
                if isinstance(chosen, dict):
                    tok = str(chosen.get("symboltoken", "")).strip()
                    if tok:
                        self._token_cache[clean] = tok
                        logger.info(
                            "Resolved Angel One token for %s via searchScrip (%s)",
                            clean,
                            chosen.get("tradingsymbol", query),
                        )
                        return tok

        logger.error(
            "Unknown Angel One token mapping for symbol %s in %s (no default fallback; "
            "add it to DEFAULT_ANGEL_TOKENS or check the tradingsymbol)",
            clean,
            exchange,
        )
        return ""

    def _parse_market_item(self, item: dict, symbol: str, exchange: str) -> Quote:
        """Parse raw SmartAPI getMarketData item into Quote with strict freshness checks."""
        clean = symbol.replace("-EQ", "").upper()
        token = str(item.get("symbolToken", ""))
        is_index = clean in ("NIFTY 50", "NIFTY", "NSEI", "^NSEI", "NIFTY BANK", "BANKNIFTY") or token == "99926000"

        ltp = float(item.get("ltp", 0.0) or 0.0)
        depth = item.get("depth", {})
        buy_levels = depth.get("buy", []) if isinstance(depth, dict) else []
        sell_levels = depth.get("sell", []) if isinstance(depth, dict) else []

        best_bid = float(buy_levels[0].get("price", 0.0) or 0.0) if buy_levels else 0.0
        best_ask = float(sell_levels[0].get("price", 0.0) or 0.0) if sell_levels else 0.0
        bid_qty = int(buy_levels[0].get("quantity", 0) or 0) if buy_levels else 0
        ask_qty = int(sell_levels[0].get("quantity", 0) or 0) if sell_levels else 0
        vol = int(item.get("tradeVolume", item.get("volume", 0)) or 0)

        # Cache exchange circuit limits
        up_c = float(item.get("upperCircuit", 0.0) or 0.0)
        low_c = float(item.get("lowerCircuit", 0.0) or 0.0)
        if up_c > 0 and low_c > 0:
            self._circuit_cache[clean] = (low_c, up_c)

        # Parse exchange feed timestamp (FAIL CLOSED IF MISSING — do NOT invent from local time)
        feed_str = item.get("exchFeedTime") or item.get("exchTradeTime")
        feed_dt = None
        if feed_str:
            for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
                try:
                    feed_dt = datetime.strptime(feed_str, fmt).replace(tzinfo=IST)
                    break
                except Exception as exc:
                    swallow(exc, "apex3/broker/angel_data_provider.py")

        now_ist = datetime.now(IST)
        if feed_dt is not None:
            age_sec = (now_ist - feed_dt).total_seconds()
            is_time_fresh = (-15.0 <= age_sec <= 15.0)
            quote_ts = feed_dt
        else:
            is_time_fresh = False
            quote_ts = now_ist

        if is_index:
            # Index quotes do not have order-book depth on the exchange.
            # Validity requires real exchange timestamp and positive LTP.
            is_fresh = bool(feed_dt is not None and is_time_fresh and ltp > 0.0)
        else:
            # Stock quotes require real exchange timestamp, positive LTP, and valid top-of-book depth
            is_valid_depth = (best_bid > 0.0 and best_ask > 0.0 and best_ask >= best_bid)
            is_fresh = bool(feed_dt is not None and is_time_fresh and ltp > 0.0 and is_valid_depth)

        return Quote(
            symbol=clean,
            exchange=exchange,
            last_price=ltp,
            bid=best_bid,
            ask=best_ask,
            volume=vol,
            timestamp=quote_ts,
            is_fresh=is_fresh,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
        )

    def get_quotes_batch(self, symbols: list[str], exchange: str = "NSE") -> dict[str, Quote]:
        """Fetch live quote snapshots for multiple symbols in a single batch request."""
        quotes: dict[str, Quote] = {}
        now_ist = datetime.now(IST)

        clean_symbols = [s.replace("-EQ", "").upper() for s in symbols]

        # Within one engine cycle the same symbol is quoted several times a few milliseconds
        # apart (position management, risk mark, entry scan). Reuse a snapshot younger than
        # the TTL instead of spending Angel's hourly quote quota on identical requests.
        now_mono_q = time.monotonic()
        cached_hits = {
            sym: self._quote_cache[(exchange, sym)][1]
            for sym in clean_symbols
            if (exchange, sym) in self._quote_cache
            and (now_mono_q - self._quote_cache[(exchange, sym)][0]) <= self._quote_cache_ttl
        }
        if clean_symbols and len(cached_hits) == len(set(clean_symbols)):
            return dict(cached_hits)

        tokens_map: dict[str, str] = {}
        for sym in clean_symbols:
            tok = self.resolve_token(sym, exchange)
            if tok:
                tokens_map[tok] = sym
            else:
                quotes[sym] = Quote(
                    symbol=sym,
                    exchange=exchange,
                    last_price=0.0,
                    bid=0.0,
                    ask=0.0,
                    volume=0,
                    timestamp=now_ist,
                    is_fresh=False,
                )

        if not tokens_map or not self._smart_api:
            for sym in clean_symbols:
                if sym not in quotes:
                    quotes[sym] = Quote(
                        symbol=sym,
                        exchange=exchange,
                        last_price=0.0,
                        bid=0.0,
                        ask=0.0,
                        volume=0,
                        timestamp=now_ist,
                        is_fresh=False,
                    )
            return quotes

        if self._rate_limiter:
            acquired = self._rate_limiter.acquire("quotes", timeout=2.0)
            if not acquired:
                logger.warning("Rate limit timeout acquiring quotes token for batch (%d symbols)", len(tokens_map))
                for sym in clean_symbols:
                    if sym not in quotes:
                        quotes[sym] = Quote(
                            symbol=sym,
                            exchange=exchange,
                            last_price=0.0,
                            bid=0.0,
                            ask=0.0,
                            volume=0,
                            timestamp=now_ist,
                            is_fresh=False,
                        )
                return quotes

        token_list = list(tokens_map.keys())
        chunk_size = 50
        for i in range(0, len(token_list), chunk_size):
            chunk = token_list[i : i + chunk_size]
            try:
                if hasattr(self._smart_api, "getMarketData"):
                    m_data = self._smart_api.getMarketData(
                        mode="FULL",
                        exchangeTokens={exchange: chunk},
                    )
                    if m_data and m_data.get("status") and "data" in m_data:
                        fetched = m_data["data"].get("fetched", [])
                        for item in fetched:
                            tok = str(item.get("symbolToken", ""))
                            sym = tokens_map.get(tok)
                            if not sym:
                                ts = str(item.get("tradingSymbol", "")).replace("-EQ", "").upper()
                                if ts in clean_symbols:
                                    sym = ts
                            if not sym and len(chunk) == 1 and len(clean_symbols) == 1:
                                sym = clean_symbols[0]
                            if sym:
                                parsed_q = self._parse_market_item(item, sym, exchange)
                                quotes[sym] = parsed_q
                                self._quote_cache[(exchange, sym)] = (time.monotonic(), parsed_q)
            except Exception as e:
                logger.error("Error in getMarketData batch chunk: %s", e)

        # Fallback for any symbols missing in batch response
        for sym in clean_symbols:
            if sym not in quotes:
                quotes[sym] = Quote(
                    symbol=sym,
                    exchange=exchange,
                    last_price=0.0,
                    bid=0.0,
                    ask=0.0,
                    volume=0,
                    timestamp=now_ist,
                    is_fresh=False,
                )

        return quotes

    def get_quote(self, symbol: str, exchange: str = "NSE") -> Quote:
        """Fetch live quote snapshot from Angel One with true market depth and exchange timestamp."""
        res = self.get_quotes_batch([symbol], exchange=exchange)
        clean = symbol.replace("-EQ", "").upper()
        return res.get(
            clean,
            Quote(
                symbol=clean,
                exchange=exchange,
                last_price=0.0,
                bid=0.0,
                ask=0.0,
                volume=0,
                timestamp=datetime.now(IST),
                is_fresh=False,
            ),
        )

    def get_historical(
        self,
        symbol: str,
        interval: str,
        from_dt: Optional[datetime] = None,
        to_dt: Optional[datetime] = None,
        exchange: str = "NSE",
    ) -> list[Candle]:
        """Fetch historical candles from Angel One."""
        clean = symbol.replace("-EQ", "").upper()
        token = self.resolve_token(clean, exchange)

        if from_dt is None:
            from_dt = datetime.now(IST) - timedelta(days=5)
        if to_dt is None:
            to_dt = datetime.now(IST)

        # Normalize interval ("5min" -> "FIVE_MINUTE", "1min" -> "ONE_MINUTE")
        angel_interval = "FIVE_MINUTE"
        if interval in ("1min", "1m", "minute"):
            angel_interval = "ONE_MINUTE"
        elif interval in ("15min", "15m"):
            angel_interval = "FIFTEEN_MINUTE"
        elif interval in ("1d", "day"):
            angel_interval = "ONE_DAY"

        # Determine bar bucket for clock boundary invalidation
        now_ts = datetime.now(IST).timestamp()
        if angel_interval == "FIVE_MINUTE":
            bar_bucket = int(now_ts) // 300
        elif angel_interval == "ONE_MINUTE":
            bar_bucket = int(now_ts) // 60
        elif angel_interval == "FIFTEEN_MINUTE":
            bar_bucket = int(now_ts) // 900
        else:
            bar_bucket = int(now_ts) // 300

        # Check short-term candle cache to prevent burst exhaustion.
        # Guard against bar-boundary race: if we just crossed a 5m boundary during market hours
        # and the cached bar hasn't caught up to the previous closed bucket, expire cache after 5s.
        now_ist_dt = datetime.now(IST)
        cache_key = (clean, interval)
        now_mono = time.monotonic()
        if cache_key in self._candle_cache:
            cached_t, cached_bucket, cached_candles = self._candle_cache[cache_key]
            if (bar_bucket == cached_bucket) and cached_candles:
                cache_ttl = self._candle_cache_ttl
                if angel_interval == "FIVE_MINUTE" and dt_time(9, 20) <= now_ist_dt.time() <= dt_time(15, 30):
                    expected_prev_epoch = (bar_bucket - 1) * 300
                    last_comp_ts = max(
                        (c.timestamp for c in cached_candles if getattr(c, "is_complete", True)),
                        default=None,
                    )
                    if (
                        last_comp_ts is not None
                        and last_comp_ts.date() == now_ist_dt.date()
                        and last_comp_ts.timestamp() < expected_prev_epoch
                    ):
                        cache_ttl = 5.0
                if (now_mono - cached_t) < cache_ttl:
                    return cached_candles

        # Check error backoff cooldown (e.g. rate limit 429)
        if cache_key in self._error_backoff:
            if now_mono < self._error_backoff[cache_key]:
                if cache_key in self._candle_cache and self._candle_cache[cache_key][2]:
                    return self._candle_cache[cache_key][2]
                return []
            else:
                del self._error_backoff[cache_key]

        if self._smart_api:
            # Per-minute ceiling (sliding window) on top of the per-second limiter.
            while self._candle_call_times and (now_mono - self._candle_call_times[0]) > 60.0:
                self._candle_call_times.popleft()
            if len(self._candle_call_times) >= self._candle_calls_per_minute:
                logger.warning("Angel One candle per-minute budget reached; serving cached candles for %s", clean)
                if cache_key in self._candle_cache and self._candle_cache[cache_key][2]:
                    return self._candle_cache[cache_key][2]
                return []
            self._candle_call_times.append(now_mono)

            if self._rate_limiter:
                acquired = self._rate_limiter.acquire("historical", timeout=4.0)
                if not acquired:
                    logger.warning("Rate limit timeout acquiring historical token for %s", clean)
                    if cache_key in self._candle_cache and self._candle_cache[cache_key][2]:
                        logger.info("Serving stale cached candles for %s due to rate limit timeout", clean)
                        return self._candle_cache[cache_key][2]
                    return []

            try:
                hist_params = {
                    "exchange": exchange,
                    "symboltoken": token,
                    "interval": angel_interval,
                    "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
                    "todate": to_dt.strftime("%Y-%m-%d %H:%M"),
                }
                res = self._smart_api.getCandleData(hist_params)
                # Space calls to respect Angel One rate limit
                time.sleep(0.35)
                if res and res.get("status") and "data" in res:
                    candles = []
                    for row in res["data"]:
                        t_str = row[0]
                        dt = datetime.fromisoformat(t_str.replace("Z", "+00:00")).astimezone(IST)
                        now_ist = datetime.now(IST)
                        int_upper = str(interval).upper()
                        if "1MIN" in int_upper or "1M" in int_upper or "ONE_MIN" in int_upper or int_upper == "MINUTE":
                            tf_min = 1
                        elif "3MIN" in int_upper or "3M" in int_upper or "THREE_MIN" in int_upper:
                            tf_min = 3
                        elif "15MIN" in int_upper or "15M" in int_upper or "FIFTEEN" in int_upper:
                            tf_min = 15
                        elif "30MIN" in int_upper or "30M" in int_upper or "THIRTY" in int_upper:
                            tf_min = 30
                        elif "60MIN" in int_upper or "60M" in int_upper or "1H" in int_upper or "HOUR" in int_upper:
                            tf_min = 60
                        elif "1D" in int_upper or "DAY" in int_upper:
                            tf_min = 1440
                        else:
                            tf_min = 5
                        is_done = now_ist >= (dt + timedelta(minutes=tf_min))
                        candles.append(
                            Candle(
                                timestamp=dt,
                                open=float(row[1]),
                                high=float(row[2]),
                                low=float(row[3]),
                                close=float(row[4]),
                                volume=int(row[5]),
                                is_complete=is_done,
                            )
                        )
                    if candles:
                        self._candle_cache[cache_key] = (now_mono, bar_bucket, candles)
                    return candles
            except Exception as e:
                logger.error("Angel One get_historical error for %s: %s", clean, e)
                self._error_backoff[cache_key] = now_mono + 10.0  # 10s cooldown
                if cache_key in self._candle_cache and self._candle_cache[cache_key][2]:
                    return self._candle_cache[cache_key][2]

        return []

    def get_instrument_info(self, symbol: str, exchange: str = "NSE") -> InstrumentInfo:
        """Fetch instrument info with verified circuit limits from exchange."""
        clean = symbol.replace("-EQ", "").upper()
        token = self.resolve_token(clean, exchange)
        low_c, up_c = self._circuit_cache.get(clean, (0.0, 0.0))
        tick = 0.05
        lot_mult = 1

        return InstrumentInfo(
            symbol=clean,
            exchange=exchange,
            tick_size=tick,
            lot_size=1,
            order_lot_size=1,
            lot_multiplier=lot_mult,
            instrument_token=token,
            upper_circuit=up_c,
            lower_circuit=low_c,
            mis_available=True,
        )
