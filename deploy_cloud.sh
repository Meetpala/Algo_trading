#!/bin/bash
# ==============================================================================
# APEX-3 Production Cloud Deployment & Hardening Script (Ubuntu / Debian LTS)
# Configures IST NTP sync, UFW inbound/outbound rules, systemd/Docker & health
# ==============================================================================
set -e

echo "=================================================================="
echo "    APEX-3 PRODUCTION CLOUD DEPLOYMENT & SECURITY HARDENING       "
echo "=================================================================="

APP_USER="${SUDO_USER:-$USER}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Never switch a user's deployment to LIVE implicitly. Validate the chosen mode
# and the minimum live credentials before changing the host or restarting Docker.
ENV_FILE="$APP_DIR/.env"
APEX3_MODE="${APEX3_MODE:-}"
if [ -z "$APEX3_MODE" ] && [ -f "$ENV_FILE" ]; then
    APEX3_MODE="$(sed -n 's/^APEX3_MODE=//p' "$ENV_FILE" | tail -n 1 | tr -d '\r"' | xargs)"
fi
APEX3_MODE="${APEX3_MODE:-paper}"
case "$(printf '%s' "$APEX3_MODE" | tr '[:upper:]' '[:lower:]')" in
    paper|live) ;;
    *) echo "ERROR: APEX3_MODE must be 'paper' or 'live'." >&2; exit 1 ;;
esac
APEX3_MODE="$(printf '%s' "$APEX3_MODE" | tr '[:upper:]' '[:lower:]')"

if [ "$APEX3_MODE" = "live" ]; then
    for REQUIRED_KEY in DASHBOARD_API_TOKEN KITE_API_KEY KITE_API_SECRET ANGEL_API_KEY ANGEL_CLIENT_CODE ANGEL_PIN ANGEL_TOTP_SECRET; do
        REQUIRED_VALUE=""
        if [ -f "$ENV_FILE" ]; then
            REQUIRED_VALUE="$(sed -n "s/^${REQUIRED_KEY}=//p" "$ENV_FILE" | tail -n 1 | tr -d '\r"' | xargs)"
        fi
        if [ -z "$REQUIRED_VALUE" ] || [ "$REQUIRED_VALUE" = "replace_with_32_byte_random_hex_token" ]; then
            echo "ERROR: Live mode is configured but $REQUIRED_KEY is missing or still a placeholder in .env." >&2
            exit 1
        fi
    done
fi

# 0. Refuse to restart the engine while it is supposed to be trading.
#    `docker compose build` + `up -d` takes the container down for a minute or more: no stop
#    management, and near the close no flatten. This runs before anything else touches the
#    host, so a badly timed deploy stops here. Override with APEX3_FORCE_DEPLOY=1.
if ! bash "$APP_DIR/scripts/market_hours_guard.sh"; then
    echo "ERROR: deploy refused during market hours (09:15-15:35 IST on a weekday)." >&2
    echo "       Deploy before the open or after 15:35, or re-run with APEX3_FORCE_DEPLOY=1." >&2
    exit 1
fi

# 1. Configure system timezone to Asia/Kolkata & enforce NTP synchronization
echo "[1/6] Configuring system timezone to Asia/Kolkata (IST) & NTP sync..."
sudo timedatectl set-timezone Asia/Kolkata
sudo timedatectl set-ntp true || true

# 2. Install Docker & Docker Compose if not already installed
if ! command -v docker &> /dev/null; then
    echo "[2/6] Installing Docker Engine..."
    sudo apt-get update
    sudo apt-get install -y ca-certificates curl gnupg lsb-release ufw

    sudo install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    sudo chmod a+r /etc/apt/keyrings/docker.gpg

    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
      $(lsb_release -cs) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

    sudo apt-get update
    sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    sudo systemctl enable docker
    sudo systemctl start docker
    sudo usermod -aG docker "$APP_USER"
    echo "Docker installed successfully."
else
    echo "[2/6] Docker is already installed."
fi

# 3. Configure Firewall (SSH 22 + HTTP 80 + HTTPS 443 + outbound; Port 5000 bound to 127.0.0.1)
echo "[3/6] Configuring UFW firewall rules (SSH 22 + HTTPS 443 + HTTP 80)..."
if command -v ufw &> /dev/null; then
    sudo ufw default deny incoming || true
    sudo ufw default allow outgoing || true
    sudo ufw allow 22/tcp comment 'SSH access' || true
    sudo ufw allow 80/tcp comment 'Let s Encrypt HTTP ACME challenge' || true
    sudo ufw allow 443/tcp comment 'APEX-3 Caddy HTTPS OAuth & Dashboard' || true
    sudo ufw delete allow 5000/tcp 2>/dev/null || true
    sudo ufw allow out 443/tcp comment 'Broker HTTPS/WSS & Telegram API' || true
    sudo ufw allow out 53/udp comment 'DNS' || true
    sudo ufw allow out 53/tcp comment 'DNS TCP' || true
    sudo ufw allow out 123/udp comment 'NTP clock sync' || true
    echo "y" | sudo ufw enable || true
fi

# 4. Install parameterized systemd unit file (for bare-venv systemd mode)
echo "[4/6] Installing parameterized systemd unit (/etc/systemd/system/apex3.service)..."
if [ -f "$APP_DIR/apex3.service" ]; then
    sed -e "s|__APEX3_USER__|$APP_USER|g" \
        -e "s|__APEX3_WORKDIR__|$APP_DIR|g" \
        "$APP_DIR/apex3.service" | sudo tee /etc/systemd/system/apex3.service > /dev/null
    sudo systemctl daemon-reload
fi

# 5. Create database and log directories with least-privilege permissions
echo "[5/6] Preparing persistent data volumes..."
mkdir -p "$APP_DIR/logs"
touch "$APP_DIR/apex3_journal.db" "$APP_DIR/info.log" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env" 2>/dev/null || true
# The container runs as uid 1000 (non-root "apex3"); the bind-mounted files it writes
# (.env token refresh, journal, log, logs/) must be owned by that uid.
chown -R 1000:1000 "$APP_DIR/.env" "$APP_DIR/apex3_journal.db" "$APP_DIR/info.log" "$APP_DIR/logs" 2>/dev/null || true
chmod 664 "$APP_DIR/apex3_journal.db" "$APP_DIR/info.log" 2>/dev/null || true
chmod -R 775 "$APP_DIR/logs" 2>/dev/null || true

# 6. Verify Static Egress IP, sync Caddyfile domain, and launch APEX-3 container
PUBLIC_IP=$(curl -s https://api.ipify.org || hostname -I | awk '{print $1}')
DASH_IP=$(echo "$PUBLIC_IP" | tr '.' '-')
HTTPS_DOMAIN="${DASH_IP}.sslip.io"

if [ -f "$APP_DIR/Caddyfile" ] && [ -n "$HTTPS_DOMAIN" ]; then
    echo "Synchronizing Caddyfile domain to $HTTPS_DOMAIN (Egress IP: $PUBLIC_IP)..."
    cat > "$APP_DIR/Caddyfile" <<EOF
$HTTPS_DOMAIN {
    reverse_proxy apex3:5000
}
EOF
fi

echo "[6/6] Building and launching APEX-3 Docker container..."
sudo docker network inspect apex-net >/dev/null 2>&1 || sudo docker network create apex-net
sudo env "APEX3_MODE=$APEX3_MODE" APEX3_GIT_SHA="$(git rev-parse HEAD)" docker compose build
sudo env "APEX3_MODE=$APEX3_MODE" docker compose up -d

# Post-deploy verification: a build that succeeded and a restart that did not leaves the OLD
# container serving and the dashboard green on old code. Compare the commit the container
# reports against the commit that was just deployed, and fail loudly on a mismatch.
echo "[verify] Checking the running container reports this commit..."
DEPLOYED_SHA="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
RUNNING_SHA="$(sudo docker compose exec -T apex3 printenv APEX3_GIT_SHA 2>/dev/null | tr -d '\r' || true)"
if [ -z "$RUNNING_SHA" ]; then
    RUNNING_SHA="$(curl -fsS "http://127.0.0.1:5000/health" 2>/dev/null | sed -n 's/.*"commit":"\([^"]*\)".*/\1/p' || true)"
fi
if [ "$RUNNING_SHA" != "$DEPLOYED_SHA" ]; then
    echo "=================================================================="
    echo "  DEPLOY VERIFICATION FAILED"
    echo "  deployed commit : $DEPLOYED_SHA"
    echo "  running commit  : ${RUNNING_SHA:-unknown}"
    echo "  The container did not pick up this commit. Check 'docker compose logs'."
    echo "=================================================================="
    exit 1
fi
echo "[verify] Running commit matches the deployed commit: $DEPLOYED_SHA"

echo ""
echo "=================================================================="
echo "  SUCCESS: APEX-3 IS NOW RUNNING ON THE CLOUD (WITH AUTO-HTTPS)!  "
echo "=================================================================="
echo "  Cloud Public IP   : $PUBLIC_IP"
echo "  HTTPS Domain      : https://$HTTPS_DOMAIN"
echo "  Operator Dashboard: https://$HTTPS_DOMAIN"
echo "  Configured Mode   : $APEX3_MODE"
echo "  Kite 1-Click Login: https://$HTTPS_DOMAIN/login/kite"
echo "  Health Check      : https://$HTTPS_DOMAIN/health"
echo ""
echo "  Next Step (Zerodha Kite App Console - developers.kite.trade):"
echo "  Set your Kite App Redirect URL to:"
echo "    https://$HTTPS_DOMAIN/auth/callback"
echo "=================================================================="
