#!/bin/bash
# CodeIncant — apply the current checkout to the running server.
# Runs ON THE SERVER as root, after the repo has been pulled. Normally started by
# deploy/deploy.sh from your dev machine; you can also run it by hand:
#   sudo bash /opt/scriptforge/deploy/server-update.sh
#
# Steps: Python deps → sandbox images → systemd unit → nginx config → restart → health check.
# Stops at the first failure. A bad nginx config is rolled back before reload.

set -euo pipefail

APP_DIR="/opt/scriptforge"
DEPLOY_DIR="${APP_DIR}/deploy"
NGINX_SITE="/etc/nginx/sites-available/scriptforge"
NGINX_LINK="/etc/nginx/sites-enabled/scriptforge"
UNIT_FILE="/etc/systemd/system/scriptforge.service"
HEALTH_URL="http://127.0.0.1:8000/health"
BACKUP_DIR="/root/scriptforge-backups"
STAMP="$(date +%Y%m%d%H%M%S)"

step() { echo; echo "=== $* ==="; }

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root (sudo)." >&2
    exit 1
fi
mkdir -p "$BACKUP_DIR"

step "Python dependencies"
"${APP_DIR}/venv/bin/pip" install -q -r "${APP_DIR}/backend/requirements.txt"
echo "ok"

step "Sandbox Docker images"
grep -vE '^\s*(#|$)' "${DEPLOY_DIR}/sandbox-images.txt" | while read -r image; do
    docker pull -q "$image"
done

# Sandbox images we build ourselves (e.g. zsh): deploy/sandbox/<name>.Dockerfile → codeincant-<name>:latest
for df in "${DEPLOY_DIR}/sandbox/"*.Dockerfile; do
    [ -e "$df" ] || continue
    name="$(basename "$df" .Dockerfile)"
    docker build -q -t "codeincant-${name}:latest" -f "$df" "${DEPLOY_DIR}/sandbox" >/dev/null
    echo "built codeincant-${name}:latest"
done

step "systemd unit"
if cmp -s "${DEPLOY_DIR}/scriptforge.service" "$UNIT_FILE"; then
    echo "unchanged"
else
    [ -f "$UNIT_FILE" ] && cp -p "$UNIT_FILE" "${BACKUP_DIR}/scriptforge.service.${STAMP}"
    cp "${DEPLOY_DIR}/scriptforge.service" "$UNIT_FILE"
    systemctl daemon-reload
    echo "updated (old copy in ${BACKUP_DIR})"
fi

step "nginx config"
if cmp -s "${DEPLOY_DIR}/nginx.conf" "$NGINX_SITE"; then
    echo "unchanged"
else
    backup="${BACKUP_DIR}/nginx-scriptforge.${STAMP}"
    cp -p "$NGINX_SITE" "$backup"
    cp "${DEPLOY_DIR}/nginx.conf" "$NGINX_SITE"
    ln -sfn "$NGINX_SITE" "$NGINX_LINK"
    if nginx -t; then
        systemctl reload nginx
        echo "updated and reloaded (old copy in ${backup})"
    else
        cp -p "$backup" "$NGINX_SITE"
        echo "nginx -t FAILED — restored previous config, nginx not reloaded." >&2
        exit 1
    fi
fi

step "Restart backend"
systemctl restart scriptforge
for i in $(seq 1 20); do
    if curl -fs -o /dev/null "$HEALTH_URL"; then
        echo "healthy after ${i}s"
        break
    fi
    if [ "$i" -eq 20 ]; then
        echo "Backend did not become healthy. Recent logs:" >&2
        journalctl -u scriptforge -n 30 --no-pager >&2
        exit 1
    fi
    sleep 1
done

step "Done — now running $(git -c safe.directory="$APP_DIR" -C "$APP_DIR" log -1 --oneline)"
