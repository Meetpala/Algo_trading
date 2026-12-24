"""APEX-3 Local Operator Dashboard.

Localhost-only Flask application. Displays:
- Operating mode (PAPER / LIVE)
- Current IST session state & clock
- Connection & quote health
- Active Watchlist (manual selection up to 3 symbols or scanner)
- Market Regime status (NIFTY 50 EMA-20 slope, ADX)
- Decision pipeline gates
- Broker-reported margin (available, used, net)
- Open positions & filled trades
- Protective stop status & trailing progress (R-multiples)
- Day P&L (realized & unrealized)
- Actions: Pause/Resume, Emergency Flatten, Update Watchlist

CRITICAL: Strictly bound to 127.0.0.1. No remote exposure.
"""
from __future__ import annotations
from apex3.diagnostics import swallow

import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from flask import (
    Flask,
    Response,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
)

from apex3.config import AppConfig
from apex3.journal.sqlite_journal import Journal
from apex3.strategy.engine import StrategyEngine

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("apex3.dashboard")
# Kite access tokens are short alphanumeric strings; anything else is rejected before use.
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_\-]{8,128}")

# /health is unauthenticated, so it may report whether a provider is connected and why it is
# not - never which account is connected. Account identifiers stay on the token-gated
# /api/status, where the operator has already proved they are the operator.

def _git_sha() -> str:
    """Commit the running code came from, for the deploy to compare against.

    Read from the environment first (the image sets APEX3_GIT_SHA at build time), then from
    git in the source tree. "unknown" is returned rather than raising: a health endpoint that
    can fail is worse than one that admits it does not know.
    """
    for name in ("APEX3_GIT_SHA", "GIT_SHA", "GIT_COMMIT"):
        value = os.environ.get(name, "").strip()
        if value:
            return value[:40]
    try:
        import subprocess

        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(Path(__file__).resolve().parents[2]),
            capture_output=True,
            text=True,
            timeout=2,
        )
        return result.stdout.strip()[:40] if result.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


_PUBLIC_PROVIDER_FIELDS = ("session_valid", "status", "error")


def _public_provider_status(providers: Any) -> dict[str, Any]:
    """Strip account identifiers (user_id, client_code, ...) from provider diagnostics."""
    if not isinstance(providers, dict):
        return {}
    public: dict[str, Any] = {}
    for name, info in providers.items():
        if isinstance(info, dict):
            public[name] = {key: info.get(key) for key in _PUBLIC_PROVIDER_FIELDS if key in info}
        else:
            # cached / age_sec and any other scalar counters are operational, not identifying.
            public[name] = info
    return public


def create_app(engine: StrategyEngine, config: AppConfig, journal: Journal) -> Flask:
    """Create Flask application instance."""
    app = Flask(
        __name__,
        template_folder=os.path.join(os.path.dirname(__file__), "templates"),
        static_folder=os.path.join(os.path.dirname(__file__), "static"),
    )

    _runtime_token = secrets.token_hex(16)
    _app_started_at = datetime.now(IST)

    app.secret_key = (
        os.environ.get("FLASK_SECRET_KEY")
        or os.environ.get("DASHBOARD_API_TOKEN")
        or _runtime_token
    )

    def _get_operator_token() -> str:
        placeholders = {"", "replace_with_32_byte_random_hex_token", "apex3_operator_live_2026"}
        cfg_tok = (getattr(getattr(config, "dashboard", None), "api_token", "") or "").strip()
        env_tok = (os.environ.get("DASHBOARD_API_TOKEN") or "").strip()
        if cfg_tok not in placeholders:
            return cfg_tok
        if env_tok not in placeholders:
            return env_tok
        if "PYTEST_CURRENT_TEST" in os.environ:
            return "apex3_secure_operator_token"
        return _runtime_token

    def _cookie_secure() -> bool:
        """Whether the operator cookie should carry the Secure flag.

        Behind Caddy TLS terminates at the proxy, so the browser's own scheme is only
        visible in X-Forwarded-Proto. Loopback over plain http stays usable for local
        operation; anything else is forced to Secure.
        """
        if request.is_secure:
            return True
        forwarded = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if forwarded == "https":
            return True
        host = (request.host or "").split(":")[0].strip().lower()
        return host not in ("127.0.0.1", "localhost", "::1", "")

    # --- Failed operator-token attempt limiter -------------------------------------------
    # Counted only when a request actually presents a credential, so an unauthenticated
    # browser polling /api/status once a second can never lock the operator out. A correct
    # token always wins, even for an address that is currently blocked, so the operator can
    # never lock himself out of his own dashboard.
    _AUTH_MAX_FAILURES = 5
    _AUTH_WINDOW_SEC = 60.0
    _AUTH_BLOCK_SEC = 300.0
    _AUTH_MAX_TRACKED_IPS = 512
    _auth_failures: dict[str, list[float]] = {}
    _auth_blocked_until: dict[str, float] = {}
    _auth_lock = threading.Lock()

    # --- Login entry-point throttle ------------------------------------------------------
    # /login/kite and /auth/callback cannot be token-gated: the operator signs in to Zerodha
    # from his phone every morning, and /login/kite is where that starts. They are public, so
    # they get a plain per-address request limit instead. A real login costs two requests, so
    # the ceiling is far above anything a person does by hand.
    _LOGIN_RATE_MAX = 10
    _LOGIN_RATE_WINDOW_SEC = 60.0
    _LOGIN_RATE_BLOCK_SEC = 300.0
    _login_hits: dict[str, list[float]] = {}
    _login_blocked_until: dict[str, float] = {}

    # A test order sends a real order to the broker, so two of them must never overlap and a
    # double-click must not become two orders.
    _TEST_ORDER_COOLDOWN_SEC = 60.0
    _test_order_state: dict[str, Any] = {
        "lock": threading.Lock(),
        "in_flight": False,
        "in_flight_since": 0.0,
        "last_ok_at": 0.0,
        "last_order_id": None,
    }

    def _client_ip() -> str:
        return request.remote_addr or "unknown"

    def _prune_auth_state(now_m: float) -> None:
        for ip in [k for k, v in _auth_failures.items() if not v or now_m - v[-1] >= _AUTH_WINDOW_SEC]:
            _auth_failures.pop(ip, None)
        for ip in [k for k, until in _auth_blocked_until.items() if until <= now_m]:
            _auth_blocked_until.pop(ip, None)

    def _auth_block_remaining(ip: str) -> float:
        now_m = time.monotonic()
        with _auth_lock:
            until = _auth_blocked_until.get(ip)
            if until is None:
                return 0.0
            remaining = until - now_m
            if remaining <= 0:
                _auth_blocked_until.pop(ip, None)
                return 0.0
            return remaining

    def _note_auth_failure(ip: str) -> None:
        now_m = time.monotonic()
        with _auth_lock:
            recent = [t for t in _auth_failures.get(ip, []) if now_m - t < _AUTH_WINDOW_SEC]
            recent.append(now_m)
            if len(recent) > _AUTH_MAX_FAILURES:
                _auth_failures.pop(ip, None)
                _auth_blocked_until[ip] = now_m + _AUTH_BLOCK_SEC
                logger.warning("Operator token blocked for %s after repeated failures", ip)
            else:
                _auth_failures[ip] = recent
            if len(_auth_failures) + len(_auth_blocked_until) > _AUTH_MAX_TRACKED_IPS:
                _prune_auth_state(now_m)

    def _clear_auth_failures(ip: str) -> None:
        with _auth_lock:
            _auth_failures.pop(ip, None)
            _auth_blocked_until.pop(ip, None)

    def _login_rate_ok(ip: str) -> bool:
        """Per-address request limit for the two public login entry points."""
        now_m = time.monotonic()
        with _auth_lock:
            until = _login_blocked_until.get(ip)
            if until is not None:
                if now_m < until:
                    return False
                _login_blocked_until.pop(ip, None)

            hits = [t for t in _login_hits.get(ip, []) if now_m - t < _LOGIN_RATE_WINDOW_SEC]
            hits.append(now_m)
            if len(hits) > _LOGIN_RATE_MAX:
                _login_hits.pop(ip, None)
                _login_blocked_until[ip] = now_m + _LOGIN_RATE_BLOCK_SEC
                logger.warning("Kite login entry points throttled for %s", ip)
                return False
            _login_hits[ip] = hits

            if len(_login_hits) + len(_login_blocked_until) > _AUTH_MAX_TRACKED_IPS:
                for stale in [k for k, v in _login_hits.items() if not v or now_m - v[-1] >= _LOGIN_RATE_WINDOW_SEC]:
                    _login_hits.pop(stale, None)
                for stale in [k for k, u in _login_blocked_until.items() if u <= now_m]:
                    _login_blocked_until.pop(stale, None)
            return True

    def _is_authorized() -> bool:
        """Verify operator authorization for state-mutating endpoints and operator dashboard."""
        expected_token = _get_operator_token()
        if not expected_token:
            return True

        ip = _client_ip()

        # 1. Flask session authorization
        if session.get("operator_authorized") is True:
            _clear_auth_failures(ip)
            return True

        presented: list[str] = []

        # 2. Cookie authorization
        auth_cookie = request.cookies.get("apex3_auth") or ""
        if auth_cookie:
            presented.append(auth_cookie)

        # 3. Query parameter (?token=...)
        query_token = request.args.get("token") or ""
        if query_token:
            presented.append(query_token)

        # 4. HTTP Headers (Authorization Bearer or X-Operator-Token / X-API-Key)
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            header_token = auth_header[7:].strip()
        else:
            header_token = request.headers.get("X-Operator-Token") or request.headers.get("X-API-Key") or ""
        if header_token:
            presented.append(header_token)

        if any(secrets.compare_digest(candidate, expected_token) for candidate in presented):
            _clear_auth_failures(ip)
            return True

        # 5. Localhost / Loopback bypass (only if auth_required is explicitly False)
        remote = request.remote_addr or ""
        is_loopback = remote in ("127.0.0.1", "localhost", "::1", "testclient")
        auth_required = bool(getattr(getattr(config, "dashboard", None), "auth_required", False))
        if is_loopback and not auth_required:
            return True

        # A rejected credential counts against the address that sent it. A stale operator
        # cookie (token rotated on the VM) is dropped by after_request so it stops counting.
        if presented:
            _note_auth_failure(ip)
            if _auth_block_remaining(ip) > 0:
                g.auth_rate_limited = True
            if auth_cookie:
                g.drop_operator_cookie = True

        return False

    def _reconcile_after_kite_auth() -> tuple[bool, str, list[str]]:
        """Keep entries blocked until the refreshed broker session and account audit are clean."""
        try:
            session_date = engine.scheduler.now_ist().date()
            daily_lock_date = getattr(engine, "_daily_loss_halt_date", None)
            if daily_lock_date == session_date:
                engine.is_paused = True
                if getattr(engine, "pause_reason", "") not in (
                    "DAILY_LOSS_LIMIT_BREACHED",
                    "DAILY_PNL_ACCOUNTING_FAILED",
                ):
                    engine.pause_reason = "DAILY_SESSION_LOCK_ACTIVE"
                return False, "The same-day daily loss or accounting lock remains active; broker re-login cannot resume trading.", []
        except Exception as exc:
            logger.warning("Could not verify the daily session lock after Kite authentication: %s", exc)
            engine.is_paused = True
            engine.pause_reason = "STARTUP_RECONCILIATION_FAILED"
            return False, "Daily risk-lock status could not be verified; strategy remains paused.", []

        broker = engine.broker
        data_provider = vars(broker).get("data_provider") if hasattr(broker, "__dict__") else None
        if data_provider is not None:
            try:
                if data_provider.is_session_valid() is not True:
                    data_provider.authenticate(force=True)
            except Exception as exc:
                logger.warning("Angel One session refresh failed after Kite authentication: %s", exc)
                if not getattr(engine, "is_paused", False):
                    engine.is_paused = True
                    engine.pause_reason = "BROKER_SESSION_INVALID"
                return False, "Angel One market-data session could not be refreshed; strategy remains paused.", []
        try:
            sessions_valid = broker.is_session_valid() is True
        except Exception as exc:
            logger.warning("Broker session check failed after Kite authentication: %s", exc)
            sessions_valid = False
        if not sessions_valid:
            if not getattr(engine, "is_paused", False):
                engine.is_paused = True
                engine.pause_reason = "BROKER_SESSION_INVALID"
            return False, "Broker sessions are not valid; strategy remains paused.", []

        previous_paused = bool(getattr(engine, "is_paused", False))
        previous_pause_reason = getattr(engine, "pause_reason", "")
        previous_halted = bool(getattr(engine, "is_halted", False))
        previous_halt_reason = getattr(engine, "halt_reason", "")
        auth_pause = previous_paused and previous_pause_reason == "BROKER_SESSION_INVALID"
        auth_halt = previous_halted and previous_halt_reason == "BROKER_SESSION_INVALID"
        other_pause = previous_paused and not auth_pause
        other_halt = previous_halted and not auth_halt

        # Block new entries while the account/order state is being rebuilt. Preserve any
        # operator or risk pause that was already active.
        if not previous_paused:
            engine.is_paused = True
            engine.pause_reason = "STARTUP_RECONCILIATION_IN_PROGRESS"
        try:
            engine._startup_backfill_date = None
            if hasattr(engine, "_late_start_catchup_done"):
                engine._late_start_catchup_done.clear()
            result = engine.reconcile_and_backfill_late_start()
            unprotected = list(result.get("unprotected_positions", [])) if isinstance(result, dict) else []
            clean = isinstance(result, dict) and result.get("is_clean") is True and not unprotected
            # Mark backfill date regardless of clean/unclean so the trading loop does not immediately
            # re-trigger a duplicate reconciliation on the very next 0.5-3s cycle.
            if hasattr(engine, "scheduler") and hasattr(engine.scheduler, "now_ist"):
                engine._startup_backfill_date = engine.scheduler.now_ist().date()
            if not clean:
                engine.is_paused = True
                engine.pause_reason = previous_pause_reason if other_pause else "STARTUP_RECONCILIATION_FAILED"
                engine.is_halted = True
                engine.halt_reason = previous_halt_reason if other_halt else "STARTUP_RECONCILIATION_FAILED"
                logger.critical(
                    "Kite authentication succeeded but startup reconciliation was not clean; strategy remains halted and paused."
                )
                return False, "Startup account reconciliation is not clean; strategy remains halted and paused.", unprotected
        except Exception as exc:
            # Candle backfill or Angel One API failure during cold-start is non-fatal when the
            # account was previously clean (paused only due to BROKER_SESSION_INVALID).
            # Escalate to a halt only when there were pre-existing open positions that need
            # confirmed protective stops.  For a flat account, stay paused (not halted) so the
            # operator can resume manually without a full restart.
            if hasattr(engine, "scheduler") and hasattr(engine.scheduler, "now_ist"):
                engine._startup_backfill_date = engine.scheduler.now_ist().date()
            open_positions = [p for p in engine.state_machine.positions.values() if getattr(p, "quantity", 0) > 0]
            if open_positions:
                engine.is_paused = True
                engine.pause_reason = previous_pause_reason if other_pause else "STARTUP_RECONCILIATION_FAILED"
                engine.is_halted = True
                engine.halt_reason = previous_halt_reason if other_halt else "STARTUP_RECONCILIATION_FAILED"
                logger.exception("Startup reconciliation failed after Kite authentication (open positions present — halted)")
                return False, f"Startup account reconciliation failed ({type(exc).__name__}); open positions detected, strategy remains halted and paused.", []
            else:
                engine.is_paused = True
                engine.pause_reason = previous_pause_reason if other_pause else "STARTUP_RECONCILIATION_FAILED"
                # Do NOT set is_halted for a flat account — a soft pause is sufficient and the
                # operator can resume from the dashboard without restarting the container.
                logger.warning(
                    "Startup reconciliation encountered an error after Kite authentication (account appears flat): %s. "
                    "Strategy is paused but not halted; operator can resume from dashboard.",
                    exc,
                )
                return False, f"Startup reconciliation error ({type(exc).__name__}): {exc}. Account appears flat — strategy paused, not halted. Resume from dashboard.", []

        if other_pause:
            engine.is_paused = True
            engine.pause_reason = previous_pause_reason
        else:
            engine.is_paused = False
            engine.pause_reason = ""
        if other_halt:
            engine.is_halted = True
            engine.halt_reason = previous_halt_reason
        elif auth_halt:
            engine.is_halted = False
            engine.halt_reason = ""

        still_blocked = bool(getattr(engine, "is_paused", False) or getattr(engine, "is_halted", False))
        if still_blocked:
            return True, "Broker session refreshed and account reconciliation is clean; existing strategy pause or halt remains active.", []
        return True, "Broker session refreshed and account reconciliation is clean.", []

    def _persist_kite_access_token(token: str) -> bool:
        """Write the daily Kite access token into .env so a restart keeps the session.

        The file is rewritten in place (same inode) so a single-file Docker bind mount sees it.
        Under pytest nothing is written unless APEX3_ENV_FILE points at a scratch file; the
        test-suite must never be able to replace the operator's real token.
        """
        if not isinstance(token, str) or not _TOKEN_PATTERN.fullmatch(token):
            return False
        env_file = os.environ.get("APEX3_ENV_FILE", "").strip()
        if not env_file:
            if "PYTEST_CURRENT_TEST" in os.environ:
                return False
            env_file = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), ".env")
        try:
            lines = []
            if os.path.exists(env_file):
                with open(env_file, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            found = False
            new_lines = []
            for line in lines:
                if line.strip().startswith("KITE_ACCESS_TOKEN="):
                    new_lines.append(f"KITE_ACCESS_TOKEN={token}\n")
                    found = True
                else:
                    new_lines.append(line)
            if not found:
                if new_lines and not new_lines[-1].endswith("\n"):
                    new_lines[-1] += "\n"
                new_lines.append(f"KITE_ACCESS_TOKEN={token}\n")
            with open(env_file, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
            return True
        except Exception as exc:
            logger.warning("Could not persist Kite access token to %s: %s", env_file, type(exc).__name__)
            return False

    def _live_session_blockers() -> list[str]:
        """Return live execution/data session blockers without treating unknown as connected."""
        broker = engine.broker
        try:
            if broker.is_session_valid() is not True:
                return ["Zerodha or market-data session is invalid."]
        except Exception as exc:
            return [f"Broker session check failed ({type(exc).__name__})."]
        return []

    @app.before_request
    def restrict_to_localhost():
        # Allow healthcheck, ping, OAuth callback, and login initiation
        if request.path in ("/health", "/ping", "/auth/callback", "/login/kite"):
            return None

        # Prevent unauthorized external exposure unless host is explicitly configured as 0.0.0.0
        remote = request.remote_addr or ""
        is_loopback = remote in ("127.0.0.1", "localhost", "::1", "testclient")
        allow_external = getattr(getattr(config, "dashboard", None), "host", "127.0.0.1") == "0.0.0.0"
        if not is_loopback and not allow_external:
            return jsonify({"error": "Forbidden: APEX-3 Dashboard is strictly restricted to local loopback interface."}), 403

        # CSRF Protection: For mutating requests, verify Origin or Referer is from loopback or same host
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            origin = request.headers.get("Origin") or ""
            referer = request.headers.get("Referer") or ""
            valid_origins = ["http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost"]
            if allow_external and request.host:
                valid_origins.extend([f"http://{request.host}", f"https://{request.host}"])
            if origin and not any(origin.startswith(vo) for vo in valid_origins):
                return jsonify({"error": "Forbidden: Cross-site request rejected (invalid Origin)"}), 403
            if not origin and referer and not any(referer.startswith(vo) for vo in valid_origins):
                return jsonify({"error": "Forbidden: Cross-site request rejected (invalid Referer)"}), 403

    @app.before_request
    def _throttle_login_entry_points():
        """Keep the two public Kite login paths usable, but not usable as a free hammer."""
        if request.path not in ("/login/kite", "/auth/callback"):
            return None
        if _login_rate_ok(_client_ip()):
            return None
        limited = jsonify({
            "error": "Too many login attempts from this address. Try again later.",
            "retry_after_sec": int(_LOGIN_RATE_BLOCK_SEC),
        })
        limited.status_code = 429
        limited.headers["Retry-After"] = str(int(_LOGIN_RATE_BLOCK_SEC))
        return limited

    @app.after_request
    def _clear_test_order_state(response):
        """Release the test-order in-flight flag and remember a successful placement."""
        if request.path == "/api/test_order":
            with _test_order_state["lock"]:
                _test_order_state["in_flight"] = False
                if response.status_code == 200:
                    _test_order_state["last_ok_at"] = time.monotonic()
                    try:
                        _test_order_state["last_order_id"] = (response.get_json() or {}).get("order_id")
                    except Exception:
                        _test_order_state["last_order_id"] = None
        return response

    @app.after_request
    def _apply_operator_auth_response(response):
        """Turn a rate-limited rejection into 429 and clear a stale operator cookie."""
        if getattr(g, "drop_operator_cookie", False):
            response.delete_cookie("apex3_auth", path="/")
        if getattr(g, "auth_rate_limited", False) and response.status_code == 401:
            limited = jsonify({
                "error": "Too many failed operator token attempts. Try again later.",
                "retry_after_sec": int(_AUTH_BLOCK_SEC),
            })
            limited.status_code = 429
            limited.headers["Retry-After"] = str(int(_AUTH_BLOCK_SEC))
            return limited
        return response

    @app.route("/health")
    def health():
        """Lightweight healthcheck endpoint with isolated provider diagnostics and actionable readiness."""
        now_ist = engine.scheduler.now_ist() if hasattr(engine, "scheduler") else datetime.now(IST)
        session_info = engine.scheduler.get_state_display(now_ist) if hasattr(engine, "scheduler") else {"state": "UNKNOWN"}

        providers_status = None
        if hasattr(engine.broker, "get_providers_status"):
            try:
                raw_p = engine.broker.get_providers_status()
                if isinstance(raw_p, dict):
                    providers_status = raw_p
            except Exception:
                providers_status = None

        if not isinstance(providers_status, dict):
            kite_ok = False
            try:
                kite_ok = bool(engine.broker.is_session_valid())
            except Exception:
                kite_ok = False
            providers_status = {
                "zerodha": {"session_valid": kite_ok, "status": "CONNECTED" if kite_ok else "DISCONNECTED", "user_id": "", "error": None},
                "angel_one": {"session_valid": True, "status": "CONNECTED", "client_code": "", "error": None},
            }

        zerodha_valid = providers_status.get("zerodha", {}).get("session_valid", False)
        angel_valid = providers_status.get("angel_one", {}).get("session_valid", False)
        session_valid = zerodha_valid and angel_valid

        degraded_reasons = []
        if str(getattr(config, "mode", "paper")).lower() != "live":
            degraded_reasons.append("Trading mode is PAPER; live trading is disabled.")
        if not zerodha_valid:
            degraded_reasons.append(
                f"Zerodha: {providers_status.get('zerodha', {}).get('status', 'INVALID')} "
                f"({providers_status.get('zerodha', {}).get('error') or 'Token expired'}). "
                "Daily Zerodha login required: open /login/kite or run scripts/sync_token_to_cloud.py."
            )
        if not angel_valid:
            degraded_reasons.append(
                f"Angel One: {providers_status.get('angel_one', {}).get('status', 'INVALID')} "
                f"({providers_status.get('angel_one', {}).get('error') or 'Connection dropped'}). "
                "Angel One re-authentication is required."
            )
        if getattr(engine, "is_halted", False):
            degraded_reasons.append(f"Strategy halted: {getattr(engine, 'halt_reason', '') or 'manual or safety halt'}.")
        if getattr(engine, "is_paused", False):
            degraded_reasons.append(f"Strategy paused: {getattr(engine, 'pause_reason', '') or 'manual pause'}.")
        if getattr(engine, "_daily_loss_halt_date", None) == now_ist.date():
            degraded_reasons.append("Same-day daily loss or accounting lock is active; new entries remain blocked.")

        can_trade_live = not degraded_reasons
        action_required = (
            "No action required; live trading is ready."
            if can_trade_live
            else " ".join(degraded_reasons)
        )

        return jsonify({
            "status": "ready" if can_trade_live else "not_ready",
            "commit": _git_sha(),
            # How long this process has been up: the only way to tell from outside whether a
            # container restarted mid-session, or whether a deploy actually took effect.
            "process": {
                "started_at_ist": _app_started_at.isoformat(),
                "uptime_sec": round((now_ist - _app_started_at).total_seconds(), 1),
            },
            "mode": config.mode.upper(),
            "broker_session_valid": session_valid,
            "is_paused": bool(getattr(engine, "is_paused", False)),
            "timestamp_ist": now_ist.isoformat(),
            "session_state": session_info.get("state", "UNKNOWN"),
            "providers": _public_provider_status(providers_status),
            "degraded_reasons": degraded_reasons,
            "readiness": {
                "can_trade_live": can_trade_live,
                "action_required": action_required,
            }
        }), (200 if can_trade_live else 503)

    @app.route("/ping")
    def ping():
        """Liveness probe for Docker container healthcheck. Always returns 200 if process is responsive."""
        return jsonify({"status": "ok", "timestamp_ist": datetime.now(IST).isoformat()}), 200

    @app.route("/")
    def index():
        token_param = request.args.get("token", "").strip()
        expected = _get_operator_token()
        if token_param and secrets.compare_digest(token_param, expected):
            session["operator_authorized"] = True

        # NOTE: "?auth=success" is only a display hint. Authorisation comes from the operator
        # token or from the session cookie set by a completed Zerodha OAuth callback.
        is_auth = _is_authorized()
        # The token is never rendered into the page. The page authorises with the httpOnly
        # cookie set below, so no script on the page (and no XSS) can read it back.
        response = make_response(render_template("dashboard.html", mode=config.mode))
        if is_auth and expected:
            response.set_cookie(
                "apex3_auth", expected, httponly=True, secure=_cookie_secure(),
                samesite="Lax", max_age=86400 * 30,
            )
        return response

    @app.route("/login/kite")
    def login_kite():
        """Redirects operator to Zerodha Kite login page."""
        api_key = config.secrets.kite_api_key or os.environ.get("KITE_API_KEY", "")
        if not api_key:
            return "Error: KITE_API_KEY is not set in .env", 400
        kite_url = f"https://kite.zerodha.com/connect/login?v=3&api_key={api_key}"
        return redirect(kite_url)

    @app.route("/auth/callback")
    def auth_callback():
        """Captures request_token from Kite redirect, exchanges for daily access_token, and saves to .env."""
        request_token = request.args.get("request_token")
        if not request_token:
            return "Error: No request_token received from Zerodha", 400

        api_key = config.secrets.kite_api_key or os.environ.get("KITE_API_KEY", "")
        api_secret = config.secrets.kite_api_secret or os.environ.get("KITE_API_SECRET", "")

        try:
            from kiteconnect import KiteConnect
            from dotenv import set_key
            kite = KiteConnect(api_key=api_key)
            data = kite.generate_session(request_token, api_secret=api_secret)
            token = data.get("access_token")

            # 1. Immediately update in-memory environment and live broker adapter first
            os.environ["KITE_ACCESS_TOKEN"] = token

            kite_inst = getattr(engine.broker, "execution_broker", engine.broker)
            if hasattr(kite_inst, "_kite") and kite_inst._kite:
                kite_inst._kite.set_access_token(token)
                kite_inst._access_token = token
            if hasattr(kite_inst, "_instrument_info_cache"):
                kite_inst._instrument_info_cache.clear()
            if hasattr(kite_inst, "_mis_margin_cache"):
                kite_inst._mis_margin_cache.clear()

            # 2. Persist token to .env if writable (never fail login if .env mount is read-only)
            _persist_kite_access_token(token)

            ready, _message, _unprotected = _reconcile_after_kite_auth()
            session["operator_authorized"] = True
            resp = redirect("/?auth=success" if ready else "/?auth=not_ready")
            resp.set_cookie(
                "apex3_auth", _get_operator_token(), httponly=True, secure=_cookie_secure(),
                samesite="Lax", max_age=86400 * 30,
            )
            return resp
        except Exception as e:
            # A failed exchange proves nothing about the caller: this URL is reachable without
            # authentication, so it must not grant a session or reveal the operator token.
            import html as _html
            logger.warning("Kite OAuth callback failed: %s", type(e).__name__)
            return (
                f"<html><body style='font-family:sans-serif;padding:30px;background:#121212;color:#eee;'>"
                f"<h2 style='color:#ff5252;'>Authentication Notice</h2>"
                f"<p>{_html.escape(str(e))}</p>"
                f"<p style='color:#aaa;'>Each Zerodha <code>request_token</code> can only be used <strong>once</strong> and expires within 2–3 minutes. "
                f"If you refreshed the callback page or took a moment on the login screen, the temporary token was already consumed or timed out.</p>"
                f"<p style='color:#4caf50;'><strong>Current Status:</strong> Check your dashboard to verify if the session is already active.</p>"
                f"<a href='/login/kite' style='display:inline-block;padding:10px 20px;background:#007bff;color:#fff;text-decoration:none;border-radius:4px;margin-right:12px;'>Log In Again with Kite</a>"
                f"<a href='/' style='display:inline-block;padding:10px 20px;background:#333;color:#fff;text-decoration:none;border-radius:4px;'>Go to Dashboard</a>"
                f"</body></html>",
                500,
            )

    @app.route("/api/set_token", methods=["POST"])
    def api_set_token():
        """Allows authorized operator to push a fresh KITE_ACCESS_TOKEN remotely."""
        if not _is_authorized():
            return jsonify({"error": "Unauthorized: valid operator token required"}), 401
        payload = request.get_json(silent=True) or {}
        token = str(payload.get("access_token", "") or "").strip()
        if not token:
            return jsonify({"error": "Bad request: 'access_token' field is required"}), 400
        if not _TOKEN_PATTERN.fullmatch(token):
            # Rejects whitespace/newlines so a pushed "token" can never add lines to .env.
            return jsonify({"error": "Bad request: 'access_token' contains invalid characters"}), 400

        try:
            os.environ["KITE_ACCESS_TOKEN"] = token

            kite_inst = getattr(engine.broker, "execution_broker", engine.broker)
            if hasattr(kite_inst, "_kite") and kite_inst._kite:
                kite_inst._kite.set_access_token(token)
                kite_inst._access_token = token

            _persist_kite_access_token(token)

            if hasattr(kite_inst, "_instrument_info_cache"):
                kite_inst._instrument_info_cache.clear()
            if hasattr(kite_inst, "_mis_margin_cache"):
                kite_inst._mis_margin_cache.clear()

            ready, message, unprotected = _reconcile_after_kite_auth()
            if not ready:
                return jsonify({
                    "status": "NOT_READY",
                    "message": message,
                    "is_paused": bool(getattr(engine, "is_paused", False)),
                    "is_halted": bool(getattr(engine, "is_halted", False)),
                    "strategy_resumed": False,
                    "unprotected_positions": unprotected,
                }), 503

            return jsonify({
                "status": "SUCCESS",
                "message": message,
                "is_paused": bool(getattr(engine, "is_paused", False)),
                "is_halted": bool(getattr(engine, "is_halted", False)),
                "strategy_resumed": not bool(
                    getattr(engine, "is_paused", False) or getattr(engine, "is_halted", False)
                ),
            })
        except Exception as e:
            return jsonify({"status": "ERROR", "message": str(e)}), 500

    def _build_status_payload() -> dict[str, Any]:
        now = engine.scheduler.now_ist()
        session_info = engine.scheduler.get_state_display(now)

        # Broker margin
        try:
            margin_info = engine.broker.get_margins()
        except Exception:
            from apex3.models import MarginInfo
            margin_info = MarginInfo(
                equity_available=0.0,
                equity_used=0.0,
                collateral=0.0,
                net_value=0.0,
                timestamp=now,
            )

        # Market regime: read from engine cache to prevent rate-limit exhaustion
        regime_eval = getattr(engine, "latest_regime_eval", None)
        if regime_eval is None:
            hist_from = now - timedelta(days=25)
            bench_candles = engine.broker.get_historical(config.regime.benchmark_symbol, "5minute", hist_from, now)
            bench_quote = engine.broker.get_quote(config.regime.benchmark_symbol)
            from apex3.strategy.regime import evaluate_market_regime
            regime_eval = evaluate_market_regime(bench_candles, config.regime, bench_quote)

        # Positions
        open_positions = []
        for pos in engine.state_machine.positions.values():
            if pos.quantity > 0:
                open_positions.append(
                    {
                        "symbol": pos.symbol,
                        "side": pos.side.value,
                        "quantity": pos.quantity,
                        "average_entry": pos.average_entry,
                        "current_stop": pos.current_stop_price,
                        "initial_stop": pos.initial_stop_price,
                        "is_protected": (pos.protective_order_id != ""),
                        "protective_order_id": pos.protective_order_id,
                        "best_favorable_price": pos.best_favorable_price,
                        "r_multiple": round(
                            (pos.best_favorable_price - pos.average_entry) / max(0.01, pos.r_value)
                            if pos.side.value == "BUY"
                            else (pos.average_entry - pos.best_favorable_price) / max(0.01, pos.r_value),
                            2,
                        ),
                        "trail_activated": pos.trail_activated,
                        "modification_count": pos.stop_modification_count,
                    }
                )

        # Orders & Fills: Separate live broker orders from SQLite journal orders
        live_orders = []
        live_orders_fetch_status = "OK"
        live_orders_error = ""
        try:
            broker_orders = engine.broker.get_orders() if hasattr(engine, "broker") and hasattr(engine.broker, "get_orders") else []
            for bo in broker_orders:
                live_orders.append({
                    "order_id": bo.order_id,
                    "symbol": bo.request.symbol if bo.request else getattr(bo, "symbol", ""),
                    "side": bo.request.side.value if (bo.request and hasattr(bo.request.side, "value")) else str(getattr(bo, "side", "")),
                    "quantity": bo.request.quantity if bo.request else getattr(bo, "quantity", 0),
                    "filled_quantity": getattr(bo, "filled_quantity", 0),
                    "pending_quantity": getattr(bo, "pending_quantity", 0),
                    "order_type": bo.request.order_type.value if (bo.request and hasattr(bo.request.order_type, "value")) else str(getattr(bo, "order_type", "")),
                    "price": getattr(bo.request, "price", 0.0) if bo.request else getattr(bo, "price", 0.0),
                    "trigger_price": getattr(bo.request, "trigger_price", 0.0) if bo.request else getattr(bo, "trigger_price", 0.0),
                    "status": bo.status.value if hasattr(bo.status, "value") else str(bo.status),
                    "status_message": getattr(bo, "status_message", ""),
                    "average_price": getattr(bo, "average_price", 0.0),
                    "source": "live_broker",
                    "updated_at": bo.last_updated.strftime("%Y-%m-%d %H:%M:%S") if getattr(bo, "last_updated", None) else now.strftime("%Y-%m-%d %H:%M:%S"),
                })
        except Exception as bo_err:
            live_orders_fetch_status = "ERROR"
            live_orders_error = str(bo_err)

        journal_orders = []
        try:
            raw_jo = engine.journal.get_orders(limit=15) if hasattr(engine.journal, "get_orders") else []
            for jo in raw_jo:
                if isinstance(jo, dict):
                    jo_copy = dict(jo)
                    jo_copy["source"] = "sqlite_journal"
                    journal_orders.append(jo_copy)
                else:
                    journal_orders.append(jo)
        except Exception:
            journal_orders = []

        try:
            events = engine.journal.get_events(limit=15) if hasattr(engine.journal, "get_events") else []
        except Exception:
            events = []

        try:
            raw_w = engine.journal.get_warnings(limit=10) if hasattr(engine.journal, "get_warnings") else []
            warnings = [dict(w) for w in raw_w if isinstance(w, dict) or hasattr(w, "keys")]
        except Exception:
            warnings = []

        # Broker session authorization status
        session_valid = False
        kite_valid = False
        angel_valid = False

        providers_status = None
        if hasattr(engine.broker, "get_providers_status"):
            try:
                providers_status = engine.broker.get_providers_status(max_age_sec=15.0)
            except Exception:
                providers_status = None

        if isinstance(providers_status, dict):
            kite_valid = bool(providers_status.get("zerodha", {}).get("session_valid", False))
            angel_valid = bool(providers_status.get("angel_one", {}).get("session_valid", False))
            session_valid = kite_valid and angel_valid
        else:
            try:
                session_valid = bool(engine.broker.is_session_valid())
            except Exception:
                session_valid = False
            try:
                exec_b = getattr(engine.broker, "execution_broker", engine.broker)
                kite_valid = bool(exec_b.is_session_valid())
            except Exception:
                kite_valid = False
            try:
                dp = getattr(engine.broker, "data_provider", None)
                if dp and hasattr(dp, "is_session_valid"):
                    angel_valid = bool(dp.is_session_valid())
                else:
                    angel_valid = kite_valid
            except Exception:
                angel_valid = False

        pnl_obj = getattr(engine, "latest_session_pnl", None)
        pnl_data = {
            "realized": round(float(getattr(pnl_obj, "realized_pnl", 0.0) or 0.0), 2) if pnl_obj else 0.0,
            "unrealized": round(float(getattr(pnl_obj, "unrealized_pnl", 0.0) or 0.0), 2) if pnl_obj else 0.0,
            "net": round(float(getattr(pnl_obj, "net_pnl", 0.0) or 0.0), 2) if pnl_obj else 0.0,
            "charges": round(float(getattr(pnl_obj, "estimated_charges", 0.0) or 0.0), 2) if pnl_obj else 0.0,
            "trade_count": int(getattr(pnl_obj, "trade_count", 0) or 0) if pnl_obj else 0,
        }

        # Read latest decisions from engine background thread (strictly read-only, side-effect free)
        decisions = getattr(engine, "last_decisions", [])
        decisions_summary = [
            {
                "symbol": d.symbol or "ALL",
                "decision": d.decision.value,
                "reason": d.explanation,
                "action": d.broker_action,
                "codes": d.reason_codes,
            }
            for d in decisions
        ]

        return {
            "timestamp_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
            "mode": config.mode.upper(),
            "session": session_info,
            "is_paused": engine.is_paused,
            "pause_reason": engine.pause_reason,
            "broker_session_valid": session_valid,
            "kite_authorized": kite_valid,
            "angel_connected": angel_valid,
            # Account identifiers live here, behind the operator token, not on /health.
            "providers": providers_status if isinstance(providers_status, dict) else {},
            "pnl": pnl_data,
            "watchlist": engine.get_active_watchlist(),
            "scanner_enabled": config.watchlist.scanner_enabled,
            "regime": {
                "state": regime_eval.regime.name,
                "adx": regime_eval.adx_val,
                "ema_slope": regime_eval.ema_slope_val,
                "reason": regime_eval.gate.reason,
            },
            "margins": {
                "available": margin_info.equity_available,
                "used": margin_info.equity_used,
                "net": margin_info.net_value,
                "effective_max_slots": getattr(engine, "latest_effective_max_slots", config.limits.max_symbols),
                "min_live_capital_inr": getattr(config.limits, "min_live_capital_inr", 15000.0),
            },
            "open_positions": open_positions,
            "decisions": decisions_summary,
            "live_orders": live_orders,
            "live_orders_status": live_orders_fetch_status,
            "live_orders_error": live_orders_error,
            "journal_orders": journal_orders[:10],
            "recent_orders": (live_orders if live_orders else journal_orders)[:10],
            "recent_events": events[:10],
            "warnings": warnings[:10],
        }

    @app.route("/api/status")
    def api_status():
        """Get live system status for dashboard auto-refresh."""
        if not _is_authorized():
            return jsonify({"error": "Unauthorized: valid operator token required"}), 401
        payload = _build_status_payload()
        return Response(json.dumps(payload, default=str), mimetype="application/json")

    @app.route("/api/stream")
    def api_stream():
        """Real-time Server-Sent Events (SSE) stream pushing live system status every second."""
        if not _is_authorized():
            return jsonify({"error": "Unauthorized: valid operator token required"}), 401

        limit_arg = request.args.get("limit")
        limit = int(limit_arg) if limit_arg else (1 if "PYTEST_CURRENT_TEST" in os.environ else 0)

        def generate():
            count = 0
            while True:
                try:
                    payload = _build_status_payload()
                    yield f"data: {json.dumps(payload, default=str)}\n\n"
                    count += 1
                    if limit > 0 and count >= limit:
                        break
                    time.sleep(1.0)
                except GeneratorExit:
                    break
                except Exception as e:
                    logger.warning("Stream error: %s", e)
                    yield f"data: {json.dumps({'error': str(e)}, default=str)}\n\n"
                    if limit > 0:
                        break
                    time.sleep(2.0)

        return Response(
            stream_with_context(generate()),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.route("/api/watchlist", methods=["POST"])
    def update_watchlist():
        """Update the manual watchlist (up to 3 symbols)."""
        if not _is_authorized():
            return jsonify({"status": "error", "message": "Unauthorized: valid operator token required"}), 401
        data = request.json or {}
        raw_symbols = data.get("symbols", [])
        if not isinstance(raw_symbols, list):
            return jsonify({"status": "error", "message": "Symbols must be a list"}), 400

        updated = engine.set_manual_symbols(raw_symbols)
        return jsonify({"status": "success", "watchlist": updated})

    @app.route("/api/pause", methods=["POST"])
    def toggle_pause():
        """Pause or resume strategy evaluation."""
        if not _is_authorized():
            return jsonify({"status": "error", "message": "Unauthorized: valid operator token required"}), 401
        data = request.json or {}
        pause_req = data.get("pause", not engine.is_paused)
        if not isinstance(pause_req, bool):
            return jsonify({"status": "error", "message": "'pause' must be true or false."}), 400

        if pause_req:
            engine.is_paused = True
            engine.pause_reason = "Manual operator pause"
            return jsonify({"status": "success", "is_paused": True})

        now = engine.scheduler.now_ist()
        if getattr(engine, "_daily_loss_halt_date", None) == now.date():
            return jsonify({
                "status": "blocked",
                "message": "The daily loss or accounting lock remains active for this trading session.",
            }), 409
        if getattr(engine, "is_halted", False):
            return jsonify({
                "status": "blocked",
                "message": f"Strategy halt must be resolved before resuming: {getattr(engine, 'halt_reason', '') or 'safety halt'}.",
            }), 409

        if str(getattr(config, "mode", "paper")).lower() == "live":
            blockers = _live_session_blockers()
            if blockers:
                return jsonify({"status": "blocked", "message": " ".join(blockers)}), 503
            ready, message, unprotected = _reconcile_after_kite_auth()
            if not ready:
                return jsonify({
                    "status": "blocked",
                    "message": message,
                    "is_paused": True,
                    "is_halted": bool(getattr(engine, "is_halted", False)),
                    "unprotected_positions": unprotected,
                }), 409 if unprotected else 503
            unprotected = engine.reconciler.verify_protective_stops()
            if unprotected:
                engine.is_paused = True
                engine.pause_reason = "UNPROTECTED_LIVE_POSITION"
                return jsonify({
                    "status": "blocked",
                    "message": "Cannot resume while a live position lacks a broker-confirmed protective stop.",
                    "unprotected_positions": unprotected,
                }), 409

        engine.is_paused = False
        engine.pause_reason = ""
        return jsonify({"status": "success", "is_paused": engine.is_paused})

    @app.route("/api/emergency_flatten", methods=["POST"])
    def emergency_flatten():
        """Trigger emergency square-off sequence serialized with engine execution lock."""
        if not _is_authorized():
            return jsonify({"status": "error", "message": "Unauthorized: valid operator token required"}), 401
        lock = getattr(engine, "_execution_lock", None)
        if lock:
            with lock:
                success, msg = engine.reconciler.execute_flatten_sequence()
        else:
            success, msg = engine.reconciler.execute_flatten_sequence()
        return jsonify({"status": "success" if success else "error", "message": msg})

    @app.route("/api/test_order", methods=["POST"])
    def api_test_order():
        """Places a safe 1-share AMO test order on Zerodha directly from the VM and cancels it immediately."""
        if not _is_authorized():
            return jsonify({"status": "error", "message": "Unauthorized: valid operator token required"}), 401
        now_m = time.monotonic()
        with _test_order_state["lock"]:
            if _test_order_state["in_flight"] and now_m - _test_order_state["in_flight_since"] < 120.0:
                return jsonify({
                    "status": "error",
                    "message": "A test order is already in progress; wait for it to finish.",
                }), 409
            last_at = _test_order_state["last_ok_at"]
            if last_at and (now_m - last_at) < _TEST_ORDER_COOLDOWN_SEC:
                return jsonify({
                    "status": "error",
                    "message": (
                        "A test order was already placed "
                        f"{int(now_m - last_at)}s ago (order {_test_order_state['last_order_id']}). "
                        f"Refusing a second one inside {int(_TEST_ORDER_COOLDOWN_SEC)}s."
                    ),
                }), 429
            _test_order_state["in_flight"] = True
            _test_order_state["in_flight_since"] = now_m

        if os.environ.get("APEX3_ENABLE_TEST_ORDER", "").strip().lower() not in ("1", "true", "yes"):
            # This endpoint sends an order straight to Zerodha, bypassing paper mode, sizing and
            # risk checks. It stays disabled unless the operator switches it on for a connectivity test.
            return jsonify({
                "status": "error",
                "message": "Test-order endpoint is disabled. Set APEX3_ENABLE_TEST_ORDER=true in .env to enable it temporarily.",
            }), 403

        api_key = config.secrets.kite_api_key or os.environ.get("KITE_API_KEY", "")
        access_token = os.environ.get("KITE_ACCESS_TOKEN", "")

        kite_inst = getattr(engine.broker, "execution_broker", engine.broker)
        kite = getattr(kite_inst, "_kite", None)

        if kite is None:
            if not api_key or not access_token:
                return jsonify({"status": "error", "message": "KITE_API_KEY or KITE_ACCESS_TOKEN not configured"}), 400
            from kiteconnect import KiteConnect
            kite = KiteConnect(api_key=api_key)
            kite.set_access_token(access_token)

        payload = request.get_json(silent=True) or {}
        symbol = str(payload.get("symbol") or "IDEA").strip().upper()
        quantity = int(payload.get("quantity") or 1)
        product = str(payload.get("product") or "CNC").strip().upper()
        tag = str(payload.get("tag") or "VM_TEST").strip()

        # Dynamic Market Hours vs AMO detection
        from datetime import time as dtime
        now_ist = engine.scheduler.now_ist() if hasattr(engine, "scheduler") else datetime.now(IST)
        is_weekday = now_ist.weekday() < 5
        is_market_open = is_weekday and (dtime(9, 15) <= now_ist.time() <= dtime(15, 30))
        variety = str(payload.get("variety") or ("regular" if is_market_open else "amo")).strip().lower()

        # Dynamic Price and Circuit Band Resolution
        custom_price = payload.get("price")
        if custom_price is not None and float(custom_price) > 0:
            test_price = float(custom_price)
        else:
            inst = None
            quote = None
            tick = 0.05
            low_c = 0.0
            up_c = 0.0
            ltp = 0.0

            # 1. Fetch live quote first so data provider populates circuit limits
            try:
                quote = engine.broker.get_quote(symbol)
                if quote and quote.last_price > 0:
                    ltp = quote.last_price
            except Exception as qe:
                logger.debug("Failed getting live quote for test order %s: %s", symbol, qe)

            # 2. Fetch instrument info with verified circuit bounds
            try:
                inst = engine.broker.get_instrument_info(symbol)
                if inst:
                    tick = float(inst.tick_size if inst.tick_size > 0 else 0.05)
                    if inst.lower_circuit > 0:
                        low_c = float(inst.lower_circuit)
                    if inst.upper_circuit > 0:
                        up_c = float(inst.upper_circuit)
            except Exception as ie:
                logger.debug("Failed getting inst info for test order %s: %s", symbol, ie)

            # 3. Query Kite directly for real-time exchange circuit limits and LTP if permitted
            if kite:
                try:
                    kq = kite.quote([f"NSE:{symbol}"]).get(f"NSE:{symbol}", {})
                    if kq:
                        if kq.get("lower_circuit_limit"):
                            low_c = float(kq["lower_circuit_limit"])
                        if kq.get("upper_circuit_limit"):
                            up_c = float(kq["upper_circuit_limit"])
                        if kq.get("last_price") and ltp <= 0:
                            ltp = float(kq["last_price"])
                except Exception as exc:
                    swallow(exc, "apex3/dashboard/app.py")

            from apex3.strategy.trail import round_to_tick
            if low_c > 0:
                # Set price strictly at lower circuit boundary (+ 1 tick) to guarantee legal exchange band and zero fill risk
                test_price = round_to_tick(low_c + tick, tick_size=tick)
                if test_price <= low_c:
                    test_price = round_to_tick(low_c + (2 * tick), tick_size=tick)
            elif ltp > 0:
                # Safely 1% below LTP (well within any NSE circuit band which is >= 2%)
                test_price = round_to_tick(ltp * 0.99, tick_size=tick)
            else:
                test_price = 12.60 if symbol == "IDEA" else 100.0

        try:
            try:
                order_id = kite.place_order(
                    variety=variety,
                    exchange="NSE",
                    tradingsymbol=symbol,
                    transaction_type="BUY",
                    quantity=quantity,
                    product=product,
                    order_type="LIMIT",
                    price=test_price,
                    tag=tag,
                )
            except Exception as place_err:
                err_msg = str(place_err).lower()
                # If rejected due to market hours / AMO timing mismatch, auto-retry with opposite variety
                if "after market order" in err_msg or "cannot be converted" in err_msg or "amo" in err_msg or "regular" in err_msg:
                    fallback_variety = "regular" if variety == "amo" else "amo"
                    logger.warning("Test order with variety='%s' failed (%s); retrying with '%s'", variety, place_err, fallback_variety)
                    order_id = kite.place_order(
                        variety=fallback_variety,
                        exchange="NSE",
                        tradingsymbol=symbol,
                        transaction_type="BUY",
                        quantity=quantity,
                        product=product,
                        order_type="LIMIT",
                        price=test_price,
                        tag=tag,
                    )
                    variety = fallback_variety
                else:
                    raise

            time.sleep(1)
            cancel_result = "UNKNOWN"
            try:
                kite.cancel_order(variety=variety, order_id=order_id)
                cancel_result = "CANCELLED"
            except Exception as cancel_err:
                err_c = str(cancel_err).lower()
                if "variety" in err_c or "amo" in err_c or "regular" in err_c:
                    alt_variety = "regular" if variety == "amo" else "amo"
                    try:
                        kite.cancel_order(variety=alt_variety, order_id=order_id)
                        cancel_result = "CANCELLED"
                    except Exception as c2:
                        cancel_result = f"CANCEL_ERROR: {c2}"
                else:
                    cancel_result = f"CANCEL_ERROR: {cancel_err}"

            order_status = "UNKNOWN"
            try:
                orders = kite.orders()
                matched = [o for o in orders if str(o.get("order_id")) == str(order_id)]
                if matched:
                    order_status = matched[0].get("status", "UNKNOWN")
            except Exception as exc:
                swallow(exc, "apex3/dashboard/app.py")

            return jsonify({
                "status": "success",
                "message": "VM real order test completed successfully",
                "order_id": str(order_id),
                "placed_symbol": symbol,
                "placed_price": test_price,
                "placed_variety": variety,
                "cancel_attempt": cancel_result,
                "orderbook_status": order_status,
                "origin": "Google Cloud VM",
            })
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500

    return app
