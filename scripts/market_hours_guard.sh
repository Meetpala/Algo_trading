#!/usr/bin/env bash
# Refuse a deploy that would restart the trading engine while it is supposed to be trading.
#
# A `docker compose build` plus `up -d` takes the engine down for a minute or more. Inside
# market hours that means no stop management and, if it lands near the flatten, no flatten at
# all - which is exactly what happened on 2026-12-22 at 14:39 IST. This guard runs before
# anything else in deploy_cloud.sh so a build in that window stops before it touches the host.
#
# Usage:  market_hours_guard.sh [--now HHMM] [--dow N] [--force]
#   --now HHMM   override the current IST clock (testing)
#   --dow N      1=Monday .. 7=Sunday (testing)
#   --force      allow the deploy anyway (same as APEX3_FORCE_DEPLOY=1)
# Exit: 0 = safe to deploy, 1 = blocked, 2 = bad usage.
set -u

MARKET_OPEN=0915
MARKET_SAFE=1535
NOW=""
DOW=""
FORCE="${APEX3_FORCE_DEPLOY:-0}"

while [ $# -gt 0 ]; do
    case "$1" in
        --now) NOW="${2:-}"; shift 2 ;;
        --dow) DOW="${2:-}"; shift 2 ;;
        --force) FORCE=1; shift ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        *) echo "market_hours_guard: unknown argument '$1'" >&2; exit 2 ;;
    esac
done

if [ -z "$NOW" ]; then
    NOW="$(TZ=Asia/Kolkata date +%H%M)"
fi
if [ -z "$DOW" ]; then
    DOW="$(TZ=Asia/Kolkata date +%u)"
fi

case "$NOW" in
    [0-2][0-9][0-5][0-9]) ;;
    *) echo "market_hours_guard: --now must be HHMM, got '$NOW'" >&2; exit 2 ;;
esac
case "$DOW" in
    [1-7]) ;;
    *) echo "market_hours_guard: --dow must be 1-7, got '$DOW'" >&2; exit 2 ;;
esac

if [ "$DOW" -gt 5 ]; then
    echo "market_hours_guard: weekend (dow=$DOW), no session to disturb."
    exit 0
fi

# String comparison is safe here: HHMM is zero-padded to four digits.
if [ "$NOW" -ge "$MARKET_OPEN" ] && [ "$NOW" -le "$MARKET_SAFE" ]; then
    if [ "$FORCE" = "1" ]; then
        echo "market_hours_guard: WARNING - ${NOW} IST is inside market hours (${MARKET_OPEN}-${MARKET_SAFE}); deploying because APEX3_FORCE_DEPLOY=1." >&2
        exit 0
    fi
    echo "==================================================================" >&2
    echo "  REFUSING TO DEPLOY DURING MARKET HOURS" >&2
    echo "  Now: ${NOW} IST, inside ${MARKET_OPEN}-${MARKET_SAFE}." >&2
    echo "  A rebuild takes the engine down: no stop management, no flatten." >&2
    echo "  Deploy before 09:15 or after 15:35, or re-run with APEX3_FORCE_DEPLOY=1." >&2
    echo "==================================================================" >&2
    exit 1
fi

echo "market_hours_guard: ${NOW} IST is outside market hours (${MARKET_OPEN}-${MARKET_SAFE}); deploy may proceed."
exit 0
