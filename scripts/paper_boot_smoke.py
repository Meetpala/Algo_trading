#!/usr/bin/env python3
"""APEX-3 paper-boot smoke test: prove the live connections without placing an order.

Usage (from the repository root, with the same .env the engine uses):

    python scripts/paper_boot_smoke.py

    --env .env          path to the .env holding the Kite and Angel credentials
    --config PATH       path to config.yaml (default: apex3/config.yaml)
    --skip-feed         skip the 5-minute feed check (saves Angel API calls)

It prints one PASS or FAIL line per check, then a summary, and exits 0 only when
every check passed. Nothing it does is a trading action:

- It refuses to run at all unless the config says ``mode: paper``.
- The execution side is a PaperBroker, the same one paper mode uses.
- KiteAdapter is built with ``live_enabled=False``, so even if something reached
  its order methods they would refuse.
- Every order method on the broker is replaced by a stub that raises
  ``OrderPlacementBlocked``, and the last check calls ``place_order`` on purpose
  and requires it to raise. Order placement is disabled in this script, not in
  config, so flipping a config flag cannot re-enable it here.

What each line proves: Kite session, the Kite margins read and the capital figure
the live engine would size on, the Angel login including TOTP, the 5-minute feed
for the universe, universe and Angel token resolution, the clock-skew check, the
session windows for today, and that the engine itself wires up in paper mode.

Running it on the live VM during market hours. It is built for that: nothing in it
places, modifies or cancels an order, it never invalidates the Kite access token
(that would break a running engine for the rest of the day), it opens no websocket,
and it closes the HTTP session and temp files it created before exiting. One side
effect is worth knowing: a fresh Angel login can replace the token a running engine
holds, and the engine's own self-heal re-authenticates within a minute. If a
position is open and that minute matters, run it before 09:15 instead.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import logging
import os
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class OrderPlacementBlocked(RuntimeError):
    """Raised by the smoke test's order guard. Never caught by trading code."""


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def _blocked(method_name: str) -> Callable[..., None]:
    def _stub(*_args, **_kwargs):
        raise OrderPlacementBlocked(
            f"{method_name}() is hard-disabled in scripts/paper_boot_smoke.py: "
            "this script never places, modifies or cancels an order"
        )

    return _stub


def install_order_guard(*brokers) -> int:
    """Replace every order method on every broker with a raising stub.

    Returns how many methods were replaced, so the report can state it as a fact
    rather than a claim.
    """
    replaced = 0
    for broker in brokers:
        if broker is None:
            continue
        for method_name in ("place_order", "modify_order", "cancel_order"):
            if hasattr(broker, method_name):
                setattr(broker, method_name, _blocked(method_name))
                replaced += 1
    return replaced


@contextmanager
def _capture_provider_errors(logger_name: str):
    """Collect log messages from a provider logger without printing them.

    Used to surface the broker's own failure reason ("Invalid totp and client
    combination") in the check line, instead of a bare "authenticate() failed".
    """
    captured: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.WARNING:
                captured.append(record.getMessage())

    handler = _Collect()
    target = logging.getLogger(logger_name)
    previous_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        yield captured
    finally:
        target.removeHandler(handler)
        target.setLevel(previous_level)


def _silence_library_logging() -> None:
    """Mute the SmartAPI client and root logging.

    The library logs the whole login request when a login fails, PIN and API key
    included, and it configures its own logger at import time. Called before the
    Angel login and again right after the library is imported, so the request dump
    never reaches this script's output.
    """
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
    root_logger.setLevel(logging.CRITICAL)
    for name in ("smartConnect", "SmartApi", "SmartApi.smartConnect", "logzero_default"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    # SmartAPI logs through logzero, which installs its own handler at import time.
    try:
        import logzero

        for handler in list(logzero.logger.handlers):
            logzero.logger.removeHandler(handler)
        logzero.logger.setLevel(logging.CRITICAL)
        logzero.logger.propagate = False
    except Exception:
        pass


def _fmt_inr(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"Rs. {value:,.2f}"


def _save_logging_state() -> dict:
    """Snapshot the logging setup so a run can put it back exactly as it found it."""
    root_logger = logging.getLogger()
    state = {
        "root_handlers": list(root_logger.handlers),
        "root_level": root_logger.level,
        "named": {},
    }
    for name in ("smartConnect", "SmartApi", "SmartApi.smartConnect", "logzero_default"):
        target = logging.getLogger(name)
        state["named"][name] = (list(target.handlers), target.level, target.propagate)
    try:
        import logzero

        state["logzero"] = (list(logzero.logger.handlers), logzero.logger.level, logzero.logger.propagate)
    except Exception:
        state["logzero"] = None
    return state


def _restore_logging_state(state: dict) -> None:
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
    for handler in state.get("root_handlers", []):
        root_logger.addHandler(handler)
    root_logger.setLevel(state.get("root_level", logging.WARNING))
    for name, (handlers, level, propagate) in state.get("named", {}).items():
        target = logging.getLogger(name)
        for handler in list(target.handlers):
            target.removeHandler(handler)
        for handler in handlers:
            target.addHandler(handler)
        target.setLevel(level)
        target.propagate = propagate
    if state.get("logzero"):
        try:
            import logzero

            handlers, level, propagate = state["logzero"]
            for handler in list(logzero.logger.handlers):
                logzero.logger.removeHandler(handler)
            for handler in handlers:
                logzero.logger.addHandler(handler)
            logzero.logger.setLevel(level)
            logzero.logger.propagate = propagate
        except Exception:
            pass


def main(argv: Optional[list[str]] = None) -> int:
    """Run the smoke test, then restore whatever logging setup we found."""
    state = _save_logging_state()
    try:
        return _run(argv)
    finally:
        _restore_logging_state(state)


def _run(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Paper-boot smoke test: prove the live connections without placing an order.",
    )
    parser.add_argument("--env", default=".env", help="path to the .env (default: .env)")
    parser.add_argument("--config", default=None, help="path to config.yaml (default: apex3/config.yaml)")
    parser.add_argument(
        "--skip-feed",
        action="store_true",
        help="skip the 5-minute feed check (avoids Angel historical API calls)",
    )
    args = parser.parse_args(argv)

    env_path = Path(args.env)
    if not env_path.exists():
        print(
            f"ERROR: {env_path} not found. Run this from the repository root, "
            "or pass --env /path/to/.env",
            file=sys.stderr,
        )
        return 1

    # Load the .env before apex3.config is imported: the config module reads the
    # environment once, at import time.
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=str(env_path), override=True)
    except Exception as exc:  # pragma: no cover - dotenv is a declared dependency
        print(f"ERROR: could not load {env_path}: {exc}", file=sys.stderr)
        return 1

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

    from apex3.broker.angel_data_provider import AngelDataProvider
    from apex3.broker.hybrid_adapter import HybridBrokerAdapter
    from apex3.broker.kite_adapter import KiteAdapter
    from apex3.broker.paper import PaperBroker
    from apex3.broker.rate_limiter import RateLimiter
    from apex3.config import load_config
    from apex3.journal.sqlite_journal import Journal
    from apex3.journal.trade_logger import TradeLogger
    from apex3.strategy.engine import StrategyEngine
    from apex3.strategy.sizer import resolve_trading_capital

    # The SmartAPI library logs the whole login request when a login fails, PIN and
    # API key included. Silence logging for this run so its output can be pasted
    # anywhere; the checks below print what matters, and the Angel check reads the
    # provider's own error message through a temporary capture handler.
    _silence_library_logging()

    now = datetime.now(IST)
    checks: list[Check] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append(Check(name=name, ok=ok, detail=detail))

    print("APEX-3 paper-boot smoke test")
    print(f"run at {now.strftime('%Y-%m-%d %H:%M:%S %Z')} | env {env_path} | nothing here can place an order")
    print("")

    # 1. Config and mode. A live-mode config stops the run before anything else.
    try:
        config = load_config(args.config)
    except Exception as exc:
        record("config and mode", False, f"config failed to load: {exc}")
        _print_checks(checks)
        return 1

    mode = str(getattr(config, "mode", "") or "").strip().lower()
    symbols = list(getattr(getattr(config, "watchlist", None), "symbols", []) or [])
    benchmark = str(getattr(getattr(config, "regime", None), "benchmark_symbol", "") or "NIFTY 50")
    if mode != "paper":
        record(
            "config and mode",
            False,
            f"mode is '{mode}', not 'paper'. This smoke test only runs in paper mode; "
            "set mode: paper in config.yaml",
        )
        _print_checks(checks)
        return 1
    record(
        "config and mode",
        True,
        f"mode=paper, capital_source={getattr(config, 'capital_source', '?')}, "
        f"{len(symbols)} radar symbols, benchmark {benchmark}, paper capital {_fmt_inr(getattr(config, 'paper_starting_capital', 0.0))}",
    )

    # 2. Credentials present. Values are never printed, only whether each key exists.
    secrets = getattr(config, "secrets", None)
    needed = {
        "KITE_API_KEY": getattr(secrets, "kite_api_key", ""),
        "KITE_ACCESS_TOKEN": getattr(secrets, "kite_access_token", ""),
        "ANGEL_API_KEY": getattr(secrets, "angel_api_key", ""),
        "ANGEL_CLIENT_CODE": getattr(secrets, "angel_client_code", ""),
        "ANGEL_PIN": getattr(secrets, "angel_pin", ""),
        "ANGEL_TOTP_SECRET": getattr(secrets, "angel_totp_secret", ""),
    }
    missing = [key for key, value in needed.items() if not str(value or "").strip()]
    record(
        "credentials present",
        not missing,
        "all of " + ", ".join(needed) + " set"
        if not missing
        else "missing from the environment: " + ", ".join(missing),
    )

    # 3. Kite session: read-only profile call. live_enabled stays False, always.
    kite = None
    kite_session_ok = False
    try:
        kite = KiteAdapter(
            api_key=getattr(secrets, "kite_api_key", ""),
            access_token=getattr(secrets, "kite_access_token", ""),
            live_enabled=False,
            allow_market_flatten=False,
        )
        diag = kite.get_session_diagnostics()
        kite_session_ok = bool(diag.get("session_valid"))
        record(
            "Kite session",
            kite_session_ok,
            f"{diag.get('status')}, user {diag.get('user_id') or 'unknown'}"
            if kite_session_ok
            else f"{diag.get('status')}: {diag.get('error')}",
        )
    except Exception as exc:
        record("Kite session", False, f"{type(exc).__name__}: {exc}")

    # 4. Kite margins read, and the capital figure the live engine would size on.
    live_capital = None
    try:
        if kite is None:
            raise RuntimeError("Kite adapter not built")
        margin_info = kite.get_margins(config.margin_segment)
        live_capital = resolve_trading_capital(margin_info, now=now)
        record(
            "Kite margins and capital",
            bool(live_capital.ok),
            live_capital.describe()
            if live_capital.ok
            else f"{live_capital.reason_code}: {live_capital.reason}",
        )
    except Exception as exc:
        record("Kite margins and capital", False, f"{type(exc).__name__}: {exc}")

    # 5. Angel login, including the TOTP step.
    angel = None
    angel_ok = False
    try:
        rate_limiter = RateLimiter(
            rates={
                "orders": float(getattr(config.rate_limits, "orders_per_second", 10.0)),
                "quotes": float(getattr(config.rate_limits, "quotes_per_second", 5.0)),
                "historical": float(getattr(config.rate_limits, "historical_per_second", 3.0)),
            }
        )
        angel = AngelDataProvider(
            api_key=getattr(secrets, "angel_api_key", ""),
            client_code=getattr(secrets, "angel_client_code", ""),
            pin=getattr(secrets, "angel_pin", ""),
            totp_secret=getattr(secrets, "angel_totp_secret", ""),
            rate_limiter=rate_limiter,
        )
        with _capture_provider_errors("apex3.broker.angel_data_provider") as provider_errors:
            # The SmartAPI client prints the whole login request on failure (PIN and
            # API key included) through a stream handler it installs on import. Import
            # it inside a redirected stderr so that handler binds to a throwaway buffer.
            discarded = io.StringIO()
            with contextlib.redirect_stderr(discarded):
                try:
                    import SmartApi  # noqa: F401
                except Exception:
                    pass
                _silence_library_logging()
                angel_ok = bool(angel.authenticate())
        diag = angel.get_session_diagnostics()
        if angel_ok:
            angel_detail = (
                f"{diag.get('status')}, client {diag.get('client_code') or 'unknown'} "
                "(TOTP generated from ANGEL_TOTP_SECRET)"
            )
        else:
            reason = provider_errors[-1] if provider_errors else diag.get("error") or "authenticate() returned False"
            angel_detail = (
                f"{diag.get('status')}: {reason}. Check ANGEL_CLIENT_CODE, ANGEL_PIN and "
                "ANGEL_TOTP_SECRET, and that this machine's clock is right (TOTP is time-based)"
            )
        record("Angel login and TOTP", angel_ok and bool(diag.get("session_valid")), angel_detail)
    except Exception as exc:
        record("Angel login and TOTP", False, f"{type(exc).__name__}: {exc}")

    # 6. Five-minute feed for the universe.
    if args.skip_feed:
        record("5m feed", True, "skipped (--skip-feed)")
    else:
        try:
            if angel is None or not angel_ok:
                raise RuntimeError("no Angel session, feed cannot be read")
            sample = [benchmark] + [s for s in symbols[:3] if s != benchmark]
            from_dt = now - timedelta(days=5)
            results: list[str] = []
            feed_ok = False
            for symbol in sample:
                try:
                    candles = angel.get_historical(symbol, "5minute", from_dt, now)
                    if candles:
                        last = max(c.timestamp for c in candles)
                        age_min = (now - last.astimezone(IST)).total_seconds() / 60.0
                        results.append(f"{symbol}: {len(candles)} bars, last {last.astimezone(IST):%Y-%m-%d %H:%M} ({age_min:.0f}m ago)")
                        if symbol == benchmark:
                            feed_ok = True
                    else:
                        results.append(f"{symbol}: 0 bars")
                except Exception as exc:
                    results.append(f"{symbol}: {type(exc).__name__}")
            record("5m feed", feed_ok, "; ".join(results))
        except Exception as exc:
            record("5m feed", False, f"{type(exc).__name__}: {exc}")

    # 7. Universe and Angel token resolution for every radar symbol.
    try:
        if angel is None:
            raise RuntimeError("Angel provider not built")
        resolved = 0
        failures: list[str] = []
        for symbol in symbols:
            try:
                if angel.resolve_token(symbol):
                    resolved += 1
                else:
                    failures.append(symbol)
            except Exception:
                failures.append(symbol)
        detail = f"{resolved}/{len(symbols)} symbols resolved to an Angel token"
        if failures:
            detail += " | unresolved: " + ", ".join(failures[:6])
        record("universe and token resolution", bool(symbols) and not failures, detail)
    except Exception as exc:
        record("universe and token resolution", False, f"{type(exc).__name__}: {exc}")

    # 8. Clock skew against exchange timestamps.
    try:
        quotes = {}
        if angel is not None and angel_ok:
            quotes = angel.get_quotes_batch([benchmark] + [s for s in symbols[:2] if s != benchmark])
        elif kite is not None and kite_session_ok:
            quotes = kite.get_quotes_batch([benchmark] + [s for s in symbols[:2] if s != benchmark])
        stamps = [q.timestamp for q in quotes.values() if q is not None and q.timestamp is not None]
        if not stamps:
            raise RuntimeError("no exchange timestamps available to compare")
        clock_guard = _build_clock_guard(config)
        status = clock_guard.observe(stamps, now)
        record("clock skew", bool(status.ok), status.describe())
    except Exception as exc:
        record("clock skew", False, f"{type(exc).__name__}: {exc}")

    # 9. Session windows for today.
    try:
        scheduler = _build_scheduler(config)
        fresh_ok, fresh_detail = scheduler.validate_calendar_freshness()
        state = scheduler.get_session_state(now)
        can_enter = scheduler.can_enter(now)
        trading_day = scheduler.is_trading_day(now.date())
        sched = config.schedule
        record(
            "session windows",
            bool(fresh_ok),
            f"state {state.name}, can_enter={can_enter}, trading_day={trading_day}, "
            f"open {sched.market_open} / entries {sched.entry_start}-{sched.entry_cutoff} / "
            f"flatten {sched.flatten_start} / close {sched.market_close} | calendar {fresh_detail}",
        )
    except Exception as exc:
        record("session windows", False, f"{type(exc).__name__}: {exc}")

    # 10. Engine wiring in paper mode, with the order guard installed first.
    guard_count = 0
    broker = None
    tmpdir = None
    try:
        paper_broker = PaperBroker(starting_margin=float(getattr(config, "paper_starting_capital", 15000.0)))
        if angel is not None and angel_ok:
            broker = HybridBrokerAdapter(data_provider=angel, execution_broker=paper_broker)
        else:
            broker = paper_broker
        guard_count = install_order_guard(broker, paper_broker, kite)
        tmpdir = Path(tempfile.mkdtemp(prefix="apex3_smoke_"))
        journal = Journal(db_path=str(tmpdir / "smoke_journal.db"))
        trade_logger = TradeLogger(log_path=str(tmpdir / "info.log"), start_date="2026-10-28")
        engine = StrategyEngine(config, broker, journal, session_tag="SMOKE", trade_logger=trade_logger)
        paper_capital = engine._resolve_trading_capital(broker.get_margins(config.margin_segment), now)
        record(
            "engine wiring (paper)",
            bool(paper_capital.ok),
            f"StrategyEngine built in paper mode; it sizes on {_fmt_inr(paper_capital.equity_inr)} "
            f"({paper_capital.source})"
            + (f"; live mode would size on {_fmt_inr(live_capital.equity_inr)} from Kite" if live_capital and live_capital.ok else ""),
        )
    except Exception as exc:
        record("engine wiring (paper)", False, f"{type(exc).__name__}: {exc}")

    # 11. The order guard itself: an attempted order must raise, not reach a broker.
    try:
        if broker is None:
            raise RuntimeError("broker not built")
        try:
            broker.place_order(None)
        except OrderPlacementBlocked:
            record(
                "order guard",
                True,
                f"place_order raised OrderPlacementBlocked; {guard_count} order methods disabled on this run",
            )
        else:
            record("order guard", False, "place_order did NOT raise: stop and investigate before trusting this run")
    except Exception as exc:
        record("order guard", False, f"{type(exc).__name__}: {exc}")

    _print_checks(checks)
    print("")
    print("session release: " + _release_sessions(angel, kite, tmpdir))

    failed = [c for c in checks if not c.ok]
    if failed:
        print("")
        print(f"RESULT: FAIL - {len(failed)} of {len(checks)} checks failed.")
        print("No order was placed: order placement is disabled in this script, not in config.")
        return 1
    print("")
    print(f"RESULT: PASS - all {len(checks)} checks passed. No order was placed.")
    return 0


def _release_sessions(angel, kite, temp_dir) -> str:
    """Close what this run opened, and leave his sessions alone.

    Deliberately no logout calls: an Angel logout can invalidate the token a
    running engine holds, and invalidating the Kite access token would break the
    engine for the rest of the day. The HTTP session we opened is closed and the
    client is discarded instead.
    """
    notes: list[str] = []
    if angel is not None:
        api = getattr(angel, "_smart_api", None)
        http_session = getattr(api, "session", None)
        if http_session is not None and hasattr(http_session, "close"):
            try:
                http_session.close()
                notes.append("Angel HTTP session closed")
            except Exception:
                notes.append("Angel HTTP session close failed (process exit closes it anyway)")
        for attribute in ("_auth_token", "_refresh_token", "_feed_token"):
            if hasattr(angel, attribute):
                setattr(angel, attribute, None)
        notes.append("Angel client discarded, no logout call")
    if kite is not None:
        notes.append("Kite access token left untouched")
    if temp_dir is not None:
        try:
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)
            notes.append("temp journal and log removed")
        except Exception:
            notes.append(f"temp dir left at {temp_dir}")
    notes.append("no websocket opened")
    return "; ".join(notes)


def _build_clock_guard(config):
    from apex3.strategy.clock import ClockGuard

    clock_cfg = getattr(config, "clock", None)
    return ClockGuard(
        max_skew_seconds=getattr(clock_cfg, "max_skew_seconds", 5.0),
        totp_warn_seconds=getattr(clock_cfg, "totp_warn_seconds", 25.0),
        min_samples=getattr(clock_cfg, "min_samples", 2),
    )


def _build_scheduler(config):
    from apex3.strategy.schedule import SessionScheduler

    return SessionScheduler(config.schedule)


def _print_checks(checks: list[Check]) -> None:
    width = max((len(c.name) for c in checks), default=10)
    for check in checks:
        label = "PASS" if check.ok else "FAIL"
        print(f"{label}  {check.name.ljust(width)}  {check.detail}")


if __name__ == "__main__":
    sys.exit(main())
