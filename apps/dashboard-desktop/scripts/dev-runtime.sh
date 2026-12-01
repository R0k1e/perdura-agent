#!/usr/bin/env bash
# Development Runtime for `tauri dev`: the source checkout's perdura, started with
# the same arguments the shell gives the bundled Runtime.
set -euo pipefail
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
if [[ "${1:-}" == "--inspect-running-host" ]]; then
  shift
  exec uv run --no-sync --project "${repo_root}/apps/perdura-cli" python -m perdura.infra.runtime.running_host "$@"
fi
exec uv run --project "${repo_root}/apps/perdura-cli" perdura "$@"
