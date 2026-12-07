#!/bin/bash
# CodeIncant — one-command deploy from your dev machine.
#
# Usage (from anywhere):
#   bash deploy/deploy.sh               # backend, deps, images, nginx, systemd
#   bash deploy/deploy.sh --frontend    # all of the above + build & upload the frontend
#   bash deploy/deploy.sh --frontend-only
#
# The server pulls from GitHub, so commit and push first — this script refuses
# to deploy if your local main has commits that aren't on origin/main.
#
# SSH key: set SCRIPTFORGE_SSH_KEY, or put it at ~/.ssh/scriptforge.key.

set -euo pipefail

SERVER="${SCRIPTFORGE_SERVER:-ubuntu@141.148.33.110}"
SSH_KEY="${SCRIPTFORGE_SSH_KEY:-$HOME/.ssh/scriptforge.key}"
APP_DIR="/opt/scriptforge"
SITE_URL="https://codeincant.dev"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

do_backend=1
do_frontend=0
case "${1:-}" in
    "")              ;;
    --frontend)      do_frontend=1 ;;
    --frontend-only) do_frontend=1; do_backend=0 ;;
    -h|--help)       sed -n 2,13p "$0"; exit 0 ;;
    *)               echo "Unknown option: $1 (see --help)" >&2; exit 1 ;;
esac

if [ ! -f "$SSH_KEY" ]; then
    echo "SSH key not found at $SSH_KEY — set SCRIPTFORGE_SSH_KEY." >&2
    exit 1
fi
SSH=(ssh -i "$SSH_KEY" -o BatchMode=yes -o ConnectTimeout=15)

step() { echo; echo "==> $*"; }

# --- Make sure what we deploy is what's on GitHub ---
cd "$REPO_ROOT"
branch="$(git rev-parse --abbrev-ref HEAD)"
if [ "$branch" != "main" ]; then
    echo "You're on '$branch'. The server deploys main — switch to main first." >&2
    exit 1
fi
git fetch -q origin main
if [ -n "$(git log origin/main..HEAD --oneline)" ]; then
    echo "Local main has commits not pushed to GitHub:" >&2
    git log origin/main..HEAD --oneline >&2
    echo "Run 'git push' first." >&2
    exit 1
fi
if [ -n "$(git status --porcelain)" ]; then
    echo "Note: you have uncommitted changes. They will NOT be deployed (only pushed commits are)."
fi

if [ "$do_backend" -eq 1 ]; then
    step "Pulling latest code on server"
    "${SSH[@]}" "$SERVER" "cd $APP_DIR && sudo git -c safe.directory=$APP_DIR pull --ff-only"

    step "Applying update on server"
    "${SSH[@]}" "$SERVER" "sudo bash $APP_DIR/deploy/server-update.sh"
fi

if [ "$do_frontend" -eq 1 ]; then
    step "Building frontend"
    cd "$REPO_ROOT/frontend"
    if command -v npm >/dev/null; then
        [ -d node_modules ] || npm ci
        VITE_API_URL="$SITE_URL" npm run build
    elif command -v docker >/dev/null; then
        # No local Node: build in a throwaway container, owned by you, not root.
        docker run --rm -v "$PWD":/app -w /app --user "$(id -u):$(id -g)" \
            -e HOME=/tmp -e VITE_API_URL="$SITE_URL" node:20-alpine \
            sh -c '[ -d node_modules ] || npm ci; npm run build'
    else
        echo "Neither npm nor docker is installed — can't build the frontend." >&2
        exit 1
    fi

    step "Uploading frontend"
    # Trailing slash copies the contents of dist/, not the folder itself.
    rsync -a --delete -e "ssh -i $(printf %q "$SSH_KEY") -o BatchMode=yes" dist/ "${SERVER}:${APP_DIR}/frontend/dist/"
fi

step "Checking $SITE_URL"
code="$(curl -s -o /dev/null -w '%{http_code}' "$SITE_URL/health")"
if [ "$code" != "200" ]; then
    echo "Public health check returned $code" >&2
    exit 1
fi
echo "Live and healthy."
