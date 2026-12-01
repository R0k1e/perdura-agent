#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
DASHBOARD_DIR="$ROOT_DIR/apps/dashboard-web"
PACKAGE_JSON="$DASHBOARD_DIR/package.json"

if [[ ! -f "$PACKAGE_JSON" ]]; then
  echo "apps/dashboard-web/scripts/start-demo.sh: dashboard package.json not found at $PACKAGE_JSON" >&2
  exit 1
fi

if [[ ! -x "$ROOT_DIR/node_modules/.bin/vite" ]]; then
  echo "apps/dashboard-web/scripts/start-demo.sh: dashboard dependencies are not installed; expected $ROOT_DIR/node_modules/.bin/vite" >&2
  echo "apps/dashboard-web/scripts/start-demo.sh: run (cd $ROOT_DIR && mise exec -- npm ci)" >&2
  exit 1
fi
if [[ ! -x "$ROOT_DIR/node_modules/.bin/tsc" ]]; then
  echo "apps/dashboard-web/scripts/start-demo.sh: dashboard dependencies are incomplete; expected $ROOT_DIR/node_modules/.bin/tsc" >&2
  echo "apps/dashboard-web/scripts/start-demo.sh: run (cd $ROOT_DIR && mise exec -- npm ci)" >&2
  exit 1
fi

if [[ -z "${VITE_PERDURA_API_TARGET:-}" ]]; then
  echo "apps/dashboard-web/scripts/start-demo.sh: VITE_PERDURA_API_TARGET is not set" >&2
  echo "apps/dashboard-web/scripts/start-demo.sh: the dev server proxies every API request to that target, and without it the proxy reaches whatever listens on 127.0.0.1:8420, usually a live instance" >&2
  echo "apps/dashboard-web/scripts/start-demo.sh: start a temporary instance (perdura --instance <temp dir> start --port <port> --no-open) and set VITE_PERDURA_API_TARGET=http://127.0.0.1:<port>" >&2
  exit 2
fi

MODE="local"

for arg in "$@"; do
  case "$arg" in
    --remote)
      MODE="remote"
      ;;
    *)
      echo "apps/dashboard-web/scripts/start-demo.sh: unsupported argument: $arg" >&2
      echo "apps/dashboard-web/scripts/start-demo.sh: supported arguments: --remote" >&2
      exit 1
      ;;
  esac
done

cd "$ROOT_DIR"

echo "apps/dashboard-web/scripts/start-demo.sh: building dashboard"
mise exec -- npm --workspace perdura-dashboard-web run build

if [[ "$MODE" == "remote" ]]; then
  echo "apps/dashboard-web/scripts/start-demo.sh: starting dashboard demo on 0.0.0.0"
  mise exec -- npm --workspace perdura-dashboard-web run dev:remote
  exit 0
fi

echo "apps/dashboard-web/scripts/start-demo.sh: starting dashboard demo on 127.0.0.1"
mise exec -- npm --workspace perdura-dashboard-web run dev
