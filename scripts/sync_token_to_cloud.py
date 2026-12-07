"""Exchange and securely sync a Zerodha access token to the configured APEX-3 cloud."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request

from dotenv import load_dotenv, set_key
from kiteconnect import KiteConnect


def extract_request_token(raw_input: str) -> str:
    raw = raw_input.strip()
    if "request_token=" in raw:
        parsed = urllib.parse.urlparse(raw)
        query = urllib.parse.parse_qs(parsed.query)
        if query.get("request_token"):
            return query["request_token"][0].strip()
        match = re.search(r"request_token=([^&\s]+)", raw)
        if match:
            return match.group(1).strip()
    return raw


def resolve_cloud_base_url(cloud_url: str | None = None) -> str:
    """Require an explicitly configured HTTPS cloud origin; never fall back to plain HTTP."""
    raw_url = (cloud_url or os.environ.get("APEX3_CLOUD_URL") or os.environ.get("CLOUD_BASE_URL") or "").strip()
    if not raw_url:
        raise ValueError("Set APEX3_CLOUD_URL to the cloud HTTPS dashboard origin or pass --cloud-url.")
    parsed = urllib.parse.urlsplit(raw_url)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError("Cloud URL must be an HTTPS origin, for example https://your-cloud-host.")
    return f"https://{parsed.netloc}"


def resolve_operator_token(operator_token: str | None = None) -> str:
    token = (operator_token or os.environ.get("DASHBOARD_API_TOKEN") or "").strip()
    if token in ("", "replace_with_32_byte_random_hex_token", "apex3_operator_live_2026"):
        raise ValueError("Set DASHBOARD_API_TOKEN in the local environment before syncing a cloud token.")
    return token


def _post_json(url: str, payload: dict, cloud_url: str, operator_token: str, timeout: int) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {operator_token}",
            "Origin": cloud_url,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Cloud token endpoint returned an unexpected response.")
    return result


def push_access_token_to_cloud(
    access_token: str,
    cloud_base_url: str | None = None,
    operator_token: str | None = None,
) -> dict:
    cloud_url = resolve_cloud_base_url(cloud_base_url)
    api_token = resolve_operator_token(operator_token)
    if not access_token.strip():
        raise ValueError("KITE_ACCESS_TOKEN is empty; no token was sent to the cloud.")
    return _post_json(
        f"{cloud_url}/api/set_token",
        {"access_token": access_token},
        cloud_url,
        api_token,
        timeout=25,
    )


def verify_cloud_status(
    cloud_base_url: str | None = None,
    operator_token: str | None = None,
) -> dict:
    cloud_url = resolve_cloud_base_url(cloud_base_url)
    api_token = resolve_operator_token(operator_token)
    request = urllib.request.Request(
        f"{cloud_url}/api/status",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Cloud status endpoint returned an unexpected response.")
    return result


def main(argv: list[str] | None = None) -> int:
    env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".env"))
    load_dotenv(env_path, override=True)

    parser = argparse.ArgumentParser(description="Securely sync a Zerodha access token to the APEX-3 cloud")
    parser.add_argument("url_or_token", nargs="?", default=None, help="Redirect URL or one-time request token")
    parser.add_argument("--cloud-url", type=str, default=None, help="Cloud HTTPS origin")
    args = parser.parse_args(argv)

    try:
        cloud_url = resolve_cloud_base_url(args.cloud_url)
        operator_token = resolve_operator_token()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.url_or_token:
        api_key = os.environ.get("KITE_API_KEY", "").strip()
        api_secret = os.environ.get("KITE_API_SECRET", "").strip()
        if not api_key or not api_secret:
            print("ERROR: KITE_API_KEY and KITE_API_SECRET are required to exchange a request token.", file=sys.stderr)
            return 2
        request_token = extract_request_token(args.url_or_token)
        try:
            kite = KiteConnect(api_key=api_key)
            data = kite.generate_session(request_token, api_secret=api_secret)
            access_token = str(data.get("access_token", "")).strip()
            if not access_token:
                raise ValueError("Zerodha did not return an access token.")
        except Exception as exc:
            print(f"ERROR: Zerodha request-token exchange failed ({type(exc).__name__}).", file=sys.stderr)
            return 1
        set_key(env_path, "KITE_ACCESS_TOKEN", access_token)
        print("[1/3] Zerodha access token generated and saved to local .env (value hidden).")
    else:
        access_token = os.environ.get("KITE_ACCESS_TOKEN", "").strip()
        if not access_token:
            print("ERROR: Supply a Zerodha redirect/request token or set KITE_ACCESS_TOKEN in .env.", file=sys.stderr)
            return 2
        print("[1/3] Using the existing local Zerodha access token (value hidden).")

    print(f"[2/3] Sending token to cloud over HTTPS: {cloud_url}/api/set_token")
    try:
        result = push_access_token_to_cloud(access_token, cloud_url, operator_token)
    except Exception as exc:
        print(f"ERROR: Cloud token sync failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    result_status = str(result.get("status", "UNKNOWN"))
    print(f"      Cloud result: {result_status}; {result.get('message', 'No status message returned.')}")

    print(f"[3/3] Checking cloud account status: {cloud_url}/api/status")
    try:
        status = verify_cloud_status(cloud_url, operator_token)
    except Exception as exc:
        print(f"ERROR: Cloud status verification failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    session_info = status.get("session") or {}
    print(
        "      Mode: {mode} | Paused: {paused} | Halted: {halted} | Session: {session}".format(
            mode=status.get("mode", "UNKNOWN"),
            paused=status.get("is_paused", "UNKNOWN"),
            halted=status.get("is_halted", "UNKNOWN"),
            session=session_info.get("state", "UNKNOWN"),
        )
    )
    if result_status != "SUCCESS":
        print("ERROR: The cloud accepted no ready-to-trade state; keep trading disabled and resolve its readiness blockers.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
