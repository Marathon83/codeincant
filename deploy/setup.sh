#!/bin/bash
# CodeIncant — Server Setup Script
# Tested on Ubuntu 22.04 LTS. Run as root on a fresh VPS.
# Works on Oracle Cloud Free Tier (ARM Ampere A1 recommended).
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Marathon83/codeincant/main/deploy/setup.sh | bash
#
# After this script:
#   1. Point codeincant.dev A record to this server's IP
#   2. certbot --nginx -d codeincant.dev -d www.codeincant.dev
#   3. Add CORS_ORIGINS to /opt/scriptforge/.env
#   4. systemctl restart scriptforge
#   5. bash deploy/deploy-frontend.sh  (from dev machine)

set -euo pipefail

APP_DIR="/opt/scriptforge"
REPO="https://github.com/Marathon83/codeincant.git"

echo "=== [1/8] System update ==="
apt-get update -q && apt-get upgrade -y -q

echo "=== [2/8] Install system packages ==="
apt-get install -y -q git nginx certbot python3-certbot-nginx python3.11 python3.11-venv python3-pip

echo "=== [3/8] Install Docker ==="
if ! command -v docker &>/dev/null; then
    curl -fsSL https://get.docker.com | sh
fi

echo "=== [4/8] Create app user ==="
id -u scriptforge &>/dev/null || useradd -r -s /usr/sbin/nologin scriptforge
usermod -aG docker scriptforge

echo "=== [5/8] Clone repo and install Python deps ==="
# Clone BEFORE creating any subdirectories: git refuses to clone into a
# non-empty directory, which used to abort this script on a fresh server.
if [ ! -d "${APP_DIR}/.git" ]; then
    if [ -d "${APP_DIR}" ] && [ -n "$(ls -A "${APP_DIR}")" ]; then
        echo "ERROR: ${APP_DIR} exists, is not empty, and is not a git checkout." >&2
        exit 1
    fi
    git clone "${REPO}" "${APP_DIR}" --depth 1
fi
mkdir -p "${APP_DIR}/frontend/dist"
python3.11 -m venv "${APP_DIR}/venv"
"${APP_DIR}/venv/bin/pip" install -q -r "${APP_DIR}/backend/requirements.txt"
chown -R scriptforge:scriptforge "${APP_DIR}"

echo "=== [6/8] Pre-pull sandbox Docker images ==="
grep -vE '^\s*(#|$)' "${APP_DIR}/deploy/sandbox-images.txt" | while read -r image; do
    docker pull "$image"
done
for df in "${APP_DIR}/deploy/sandbox/"*.Dockerfile; do
    [ -e "$df" ] || continue
    docker build -q -t "codeincant-$(basename "$df" .Dockerfile):latest" -f "$df" "${APP_DIR}/deploy/sandbox"
done
echo "Images ready."

echo "=== [7/8] Open firewall ports (Oracle Cloud Ubuntu blocks 80/443 by default) ==="
# Oracle Cloud's Ubuntu images ship with iptables rules that block all ports
# except 22. These rules persist across reboots via iptables-persistent.
if iptables -L INPUT -n | grep -q "DROP\|REJECT"; then
    iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80  -j ACCEPT
    iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
    apt-get install -y -q iptables-persistent
    netfilter-persistent save
    echo "Firewall rules saved."
else
    echo "No blocking rules detected — skipping iptables update."
fi

echo "=== [8/8] Install systemd service and nginx config ==="
cp "${APP_DIR}/deploy/scriptforge.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable scriptforge

# Disable default nginx site
rm -f /etc/nginx/sites-enabled/default
cp "${APP_DIR}/deploy/nginx.conf" /etc/nginx/sites-available/scriptforge
ln -sf /etc/nginx/sites-available/scriptforge /etc/nginx/sites-enabled/scriptforge

echo ""
echo "======================================================"
echo " Setup complete. Next steps:"
echo ""
echo " 1. Set codeincant.dev A record → $(curl -s ifconfig.me 2>/dev/null || echo '<this server IP>')"
echo " 2. nginx -t && systemctl reload nginx"
echo " 3. certbot --nginx -d codeincant.dev -d www.codeincant.dev"
echo " 4. Set CORS_ORIGINS in /opt/scriptforge/.env:"
echo "    echo 'CORS_ORIGINS=https://codeincant.dev,https://www.codeincant.dev' >> ${APP_DIR}/.env"
echo " 5. Restart backend to pick up new CORS_ORIGINS:"
echo "    systemctl restart scriptforge"
echo " 6. Build and deploy frontend from your dev machine:"
echo "    bash deploy/deploy-frontend.sh"
echo " 7. curl https://codeincant.dev/health  # should return {\"status\":\"ok\"}"
echo "======================================================"
