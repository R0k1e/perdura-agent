#!/usr/bin/env bash
set -euo pipefail

PERDURA_INSTANCE_DIR="${PERDURA_INSTANCE_DIR:-${HOME}/.perdura}"
UV_TOOL_BIN_DIR="${HOME}/.local/bin"
MISE_INSTALL_URL="${MISE_INSTALL_URL:-https://mise.run}"
# Perdura-owned files outside the instance and the checkout. `perdura uninstall`
# reads the install record and removes the scoped cache directory.
PERDURA_INSTALL_RECORD="${HOME}/.perdura.install"
PERDURA_CACHE_DIR="${HOME}/.cache/perdura-install"
PERDURA_PATH_MARKER_START="# >>> perdura tool path >>>"
PERDURA_PATH_MARKER_END="# <<< perdura tool path <<<"
CURL_RETRY_ARGS=(
  --retry 5
  --retry-all-errors
  --connect-timeout 20
)

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." 2>/dev/null && pwd || pwd)"

PREPARE_SYSTEM=0
WITH_BROWSER=0
SKIP_DASHBOARD=0
REPO_TOOLCHAINS_INSTALLED=0
PROJECT_SYNCED=0
PROJECT_PYTHON=""
PROJECT_UV=""
PROJECT_NODE=""
PROJECT_NPM=""
MISE_RETRY_DIR=""
CLI_SELECTED=0
SANDBOX_STATEMENT=""
SANDBOX_NEXT_ACTION=""

usage() {
  cat <<'EOF'
Usage: install.sh [--prepare-system] [--with-browser] [--skip-dashboard]

Source checkout install:
  git clone https://github.com/R0k1e/perdura-agent.git
  cd perdura-agent
  ./scripts/install.sh

Default installation prepares the current user's locked Python runtime,
Dashboard and validated CLI launcher. It never requests sudo or installs
system packages, Tailscale or Chromium. It needs git, curl, ca-certificates
and an ordinary (non-root) user.

--prepare-system explicitly installs supported OS prerequisites before core
builds. On Linux it installs the root-owned namespace constructor and, where
required, its AppArmor profile. Without it a Linux host has no sandbox: jobs run
unsandboxed under permission checks. Only preparation uses sudo, which must
already be installed; remote-access service configuration remains separate
administrator work.
--with-browser installs the browser Plugin's Playwright package into the Instance and
downloads and verifies Chromium after core CLI selection.
Failure exits 1 while the installed core CLI remains usable.
--skip-dashboard skips the Dashboard and Node build. Build later with:
  npm ci && npm --workspace perdura-dashboard-web run build

Run perdura status to read recorded installation checks; use Dashboard Recheck
for a fresh capability report. User-only
installation does not prove isolation support. Missing native build headers
can require --prepare-system or administrator preparation on your platform.
Remote access is optional: perdura remote-access status / setup / login.

EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      echo "--version is not accepted by the source checkout installer; clone the repository and rerun ./scripts/install.sh" >&2
      exit 2
      ;;
    --prepare-system)
      PREPARE_SYSTEM=1
      shift
      ;;
    --with-browser)
      WITH_BROWSER=1
      shift
      ;;
    --skip-dashboard)
      SKIP_DASHBOARD=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

log() {
  echo "[install] $*"
}

read_mise_tool_version() {
  local mise_file="$1"
  local tool_name="$2"
  if [[ ! -f "${mise_file}" ]]; then
    echo "mise contract file does not exist: ${mise_file}" >&2
    return 1
  fi
  awk -F'"' -v tool_name="${tool_name}" '
    /^\[tools\]/ { in_tools = 1; next }
    /^\[/ { in_tools = 0 }
    in_tools && $1 ~ "^[[:space:]]*" tool_name "[[:space:]]*=[[:space:]]*$" { print $2; exit }
  ' "${mise_file}"
}

ensure_tool_bin_on_path() {
  case ":${PATH}:" in
    *":${UV_TOOL_BIN_DIR}:"*) ;;
    *)
      export PATH="${UV_TOOL_BIN_DIR}:${PATH}"
      ;;
  esac
  hash -r 2>/dev/null || true
}

persist_tool_bin_path() {
  local profile
  # The block below creates each of these profiles that is missing.
  for profile in .profile .bashrc .zshrc; do
    if [[ ! -e "${HOME}/${profile}" && ! -L "${HOME}/${profile}" ]]; then
      record_install_fact "created_file=${HOME}/${profile}"
    fi
  done
  "${PROJECT_PYTHON}" - "${HOME}" "${UV_TOOL_BIN_DIR}:$(dirname "${PROJECT_UV}")" \
    "${PERDURA_PATH_MARKER_START}" "${PERDURA_PATH_MARKER_END}" <<'PY'
import os
import shlex
import stat
import sys
import tempfile
from pathlib import Path

home, selected_path, start, end = sys.argv[1:]
start_line, end_line = os.fsencode(start), os.fsencode(end)
block = os.fsencode(f'{start}\nexport PATH={shlex.quote(selected_path)}:"$PATH"\n{end}\n')
profiles = [".profile", ".bashrc", ".zshrc"]
for name in (".bash_profile", ".bash_login"):
    login = Path(home) / name
    if login.exists() or login.is_symlink():
        profiles.append(name)
        break
for name in profiles:
    path = Path(home) / name
    contents = path.read_bytes() if path.exists() else b""
    updated = []
    inside = False
    found = False
    for line in contents.splitlines(keepends=True):
        marker = line.rstrip(b"\r\n")
        if marker == start_line:
            if inside or found:
                raise ValueError(f"Nested or duplicate Perdura PATH block: {path}")
            inside = True
            found = True
            updated.append(block)
        elif marker == end_line:
            if not inside:
                raise ValueError(f"Unmatched Perdura PATH block end: {path}")
            inside = False
        elif not inside:
            updated.append(line)
    if inside:
        raise ValueError(f"Unterminated Perdura PATH block: {path}")
    retained = b"".join(updated)
    if not found:
        separator = b"\n" if retained and not retained.endswith(b"\n") else b""
        retained += separator + block
    target = path.resolve()
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o600
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.perdura-", delete=False) as stream:
            pending = Path(stream.name)
            stream.write(retained)
        pending.chmod(mode)
        os.replace(pending, target)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
PY
}

# The installer prepares the instance directory and nothing inside it. The
# runtime owns its contents: settings and setup phase are Messages in the
# instance MessageLog, secrets live in the configured secret backend, and
# ~/.perdura/config.yml is an optional overlay that only an operator writes.
# Seeding files here is not merely redundant — the instance generation gate
# rejects an instance that contains secrets.env or setup_state.json.
ensure_instance_dir() {
  local instance_dir="$1"
  mkdir -p "${instance_dir}"
}

# The install record is a plain key=value file naming what this installer
# created outside the checkout and the Instance, so that uninstall removes
# exactly that: the mise it installed with its tool versions, state and caches,
# never a mise that was already there; the shell profiles it created; and the
# home directories it created, which uninstall removes once they are empty.
# A fact is recorded before the installer creates what it names. Recording
# runs no other program, so it works on whatever PATH the installer started with.
record_install_fact() {
  local line="$1"
  local recorded
  if [[ -f "${PERDURA_INSTALL_RECORD}" ]]; then
    while IFS= read -r recorded || [[ -n "${recorded}" ]]; do
      [[ "${recorded}" == "${line}" ]] && return 0
    done < "${PERDURA_INSTALL_RECORD}"
  fi
  printf '%s\n' "${line}" >> "${PERDURA_INSTALL_RECORD}"
}

# Record each directory under the home, from the given ones up, that does not
# exist yet: this installation is about to create it.
record_created_home_directories() {
  local directory
  [[ -d "${HOME}" ]] || return 0
  for directory in "$@"; do
    while [[ "${directory}" == "${HOME}"/* && ! -e "${directory}" && ! -L "${directory}" ]]; do
      record_install_fact "created_dir=${directory}"
      directory="${directory%/*}"
    done
  done
}

# Record an absent directory a newly installed mise will create, by its key.
record_absent_mise_directory() {
  local key="$1"
  local directory="$2"
  if [[ ! -e "${directory}" && ! -L "${directory}" ]]; then
    record_install_fact "${key}=${directory}"
  fi
}

mise_installed_by_perdura() {
  grep -qxF 'mise_installed_by_perdura=1' "${PERDURA_INSTALL_RECORD}" 2>/dev/null
}

mise_data_dir() {
  printf '%s\n' "${MISE_DATA_DIR:-${XDG_DATA_HOME:-${HOME}/.local/share}/mise}"
}

mise_cache_dir() {
  if [[ -n "${MISE_CACHE_DIR:-}" ]]; then
    printf '%s\n' "${MISE_CACHE_DIR}"
  elif [[ -n "${XDG_CACHE_HOME:-}" ]]; then
    printf '%s\n' "${XDG_CACHE_HOME}/mise"
  elif [[ "$(uname -s)" == "Darwin" ]]; then
    printf '%s\n' "${HOME}/Library/Caches/mise"
  else
    printf '%s\n' "${HOME}/.cache/mise"
  fi
}

mise_state_dir() {
  printf '%s\n' "${MISE_STATE_DIR:-${XDG_STATE_HOME:-${HOME}/.local/state}/mise}"
}

# mise verifies tool attestations with sigstore-rust, which keeps its trust
# root in its own platform cache directory.
sigstore_cache_dir() {
  if [[ "$(uname -s)" == "Darwin" ]]; then
    printf '%s\n' "${HOME}/Library/Caches/dev.sigstore.sigstore-rust"
  else
    printf '%s\n' "${XDG_CACHE_HOME:-${HOME}/.cache}/sigstore-rust"
  fi
}

install_mise() {
  if command -v mise >/dev/null 2>&1; then
    log "mise is already installed: $(command -v mise)"
    ensure_tool_bin_on_path
    return
  fi
  # Before the mise download: what it creates is what is still absent now.
  record_created_home_directories \
    "$(dirname "$(mise_data_dir)")" \
    "$(dirname "$(mise_state_dir)")" \
    "$(dirname "$(mise_cache_dir)")" \
    "$(dirname "$(sigstore_cache_dir)")"
  record_absent_mise_directory mise_state_dir "$(mise_state_dir)"
  record_absent_mise_directory mise_cache_dir "$(mise_cache_dir)"
  record_absent_mise_directory mise_sigstore_cache_dir "$(sigstore_cache_dir)"
  log "Installing mise into the current user environment"
  log "Running: curl ${CURL_RETRY_ARGS[*]} -LsSf ${MISE_INSTALL_URL} | sh"
  curl "${CURL_RETRY_ARGS[@]}" -LsSf "${MISE_INSTALL_URL}" | sh || return 1
  ensure_tool_bin_on_path
  mise --version || return 1
  record_install_fact "mise_installed_by_perdura=1"
  record_install_fact "mise_bin=$(command -v mise)"
  record_install_fact "mise_data_dir=$(mise_data_dir)"
}

record_installed_tools() {
  mise_installed_by_perdura || return 0
  local spec tool_path
  for spec in "$@"; do
    tool_path="$(mise -C "${REPO_ROOT}" where "${spec}" 2>/dev/null || true)"
    if [[ -n "${tool_path}" ]]; then
      record_install_fact "mise_tool_path=${tool_path}"
    fi
  done
  return 0
}

is_local_source_install() {
  local checkout_root
  local tracked_script
  [[ -f "${SCRIPT_DIR}/install.sh" ]] || return 1
  checkout_root="$(git -C "${SCRIPT_DIR}" rev-parse --show-toplevel 2>/dev/null || true)"
  [[ -n "${checkout_root}" ]] || return 1
  tracked_script="$(git -C "${checkout_root}" ls-files --full-name -- scripts/install.sh 2>/dev/null || true)"
  [[ "${tracked_script}" == "scripts/install.sh" ]] || return 1
  [[ "$(realpath "${SCRIPT_DIR}/install.sh")" == "$(realpath "${checkout_root}/scripts/install.sh")" ]] || return 1
  REPO_ROOT="${checkout_root}"
}

read_local_tool_version() {
  read_mise_tool_version "${REPO_ROOT}/mise.toml" "$1"
}

run_repo_cmd() {
  local executable
  case "$1" in
    uv) executable="${PROJECT_UV}" ;;
    node) executable="${PROJECT_NODE}" ;;
    npm) executable="${PROJECT_NPM}" ;;
    *) echo "Unsupported installer command: $1" >&2; return 1 ;;
  esac
  shift
  [[ -n "${executable}" && -x "${executable}" ]] || {
    echo "Selected installer executable is unavailable: ${executable}" >&2
    return 1
  }
  log "Running: ${executable} $*"
  (cd "${REPO_ROOT}" && env -u VIRTUAL_ENV UV_PROJECT_ENVIRONMENT="${REPO_ROOT}/.venv-production" \
    UV_CACHE_DIR="${PERDURA_CACHE_DIR}/uv" npm_config_cache="${PERDURA_CACHE_DIR}/npm" "${executable}" "$@")
}

resolve_repo_executable() {
  local binary="$1"
  local tool="$2"
  local executable
  executable="$(mise -C "${REPO_ROOT}" which "${binary}" --tool "${tool}")" || return 1
  [[ "${executable}" == /* && -x "${executable}" ]] || {
    echo "mise resolved an invalid ${binary} executable for ${tool}: ${executable}" >&2
    return 1
  }
  printf '%s\n' "${executable}"
}

report_toolchain_download_failure() {
  log "Toolchain download failed. It needs github.com, mise.run and nodejs.org." >&2
  log "Rerun ./scripts/install.sh to retry; tools that finished are kept." >&2
  log "On a slow network allow longer and one download at a time: MISE_HTTP_TIMEOUT=30m MISE_JOBS=1 ./scripts/install.sh" >&2
  log "Behind a proxy, set HTTPS_PROXY before running the installer." >&2
}

retry_toolchain_install_with_bootstrapped_mise() {
  MISE_RETRY_DIR="$(mktemp -d "${PERDURA_CACHE_DIR}/mise-retry.XXXXXX")" || return 1
  local candidate="${MISE_RETRY_DIR}/mise"
  log "Retrying toolchain verification with a freshly bootstrapped Mise in the installer cache."
  curl "${CURL_RETRY_ARGS[@]}" -LsSf "${MISE_INSTALL_URL}" |
    MISE_INSTALL_PATH="${candidate}" sh || return 1
  [[ -x "${candidate}" ]] || return 1
  export PATH="${MISE_RETRY_DIR}:${PATH}"
  mise -C "${REPO_ROOT}" install --yes "$@"
}

install_pinned_toolchains() {
  local install_log
  local diagnostics
  local result=0
  mkdir -p "${PERDURA_CACHE_DIR}" || return 1
  install_log="$(mktemp "${PERDURA_CACHE_DIR}/toolchain-install.XXXXXX")" || return 1
  mise -C "${REPO_ROOT}" install --yes "$@" 2>"${install_log}" || result=$?
  cat "${install_log}" >&2
  diagnostics="$(<"${install_log}")"
  rm -f -- "${install_log}"
  if (( result == 0 )); then
    return 0
  fi
  case "${diagnostics}" in
    *'GitHub artifact attestations verification failed'*)
      retry_toolchain_install_with_bootstrapped_mise "$@"
      ;;
    *) return "${result}" ;;
  esac
}

install_repo_toolchains() {
  if [[ "${REPO_TOOLCHAINS_INSTALLED}" == "1" ]]; then
    return
  fi
  local selected_tools=(python uv)
  if [[ "${SKIP_DASHBOARD}" != "1" ]]; then
    selected_tools+=(node)
  fi
  local tool_specs=()
  local tool_name
  local tool_version
  for tool_name in "${selected_tools[@]}"; do
    tool_version="$(read_local_tool_version "${tool_name}")" || return 1
    if [[ -z "${tool_version}" ]]; then
      echo "Tool '${tool_name}' is missing or empty in ${REPO_ROOT}/mise.toml [tools]." >&2
      return 1
    fi
    tool_specs+=("${tool_name}@${tool_version}")
  done
  install_mise || {
    report_toolchain_download_failure
    return 1
  }
  log "Installing source runtime toolchains from ${REPO_ROOT}/mise.toml: ${tool_specs[*]}"
  install_pinned_toolchains "${tool_specs[@]}" || {
    report_toolchain_download_failure
    return 1
  }
  record_installed_tools "${tool_specs[@]}"
  PROJECT_PYTHON="$(resolve_repo_executable python "${tool_specs[0]}")" || return 1
  PROJECT_UV="$(resolve_repo_executable uv "${tool_specs[1]}")" || return 1
  export UV_PYTHON="${PROJECT_PYTHON}"
  export PATH="$(dirname "${PROJECT_PYTHON}"):$(dirname "${PROJECT_UV}"):${PATH}"
  if [[ "${SKIP_DASHBOARD}" != "1" ]]; then
    PROJECT_NODE="$(resolve_repo_executable node "${tool_specs[2]}")" || return 1
    PROJECT_NPM="$(resolve_repo_executable npm "${tool_specs[2]}")" || return 1
    export PATH="$(dirname "${PROJECT_NODE}"):$(dirname "${PROJECT_NPM}"):${PATH}"
  fi
  REPO_TOOLCHAINS_INSTALLED=1
}

detect_pkg_manager() {
  if command -v apt-get >/dev/null 2>&1; then
    echo "apt-get"
    return
  fi
  if command -v dnf >/dev/null 2>&1; then
    echo "dnf"
    return
  fi
  if command -v yum >/dev/null 2>&1; then
    echo "yum"
    return
  fi
  if command -v brew >/dev/null 2>&1; then
    echo "brew"
    return
  fi
  if command -v pacman >/dev/null 2>&1; then
    echo "pacman"
    return
  fi
  echo ""
}

# A package manager downloads through the caller's proxy, and sudo's env_reset
# drops it; the proxy names that are set are kept for that one command.
sudo_keeping_proxy() {
  local kept="" name
  for name in HTTPS_PROXY HTTP_PROXY NO_PROXY ALL_PROXY https_proxy http_proxy no_proxy all_proxy; do
    if [[ -n "${!name:-}" ]]; then
      kept="${kept:+${kept},}${name}"
    fi
  done
  if [[ -n "${kept}" ]]; then
    sudo --preserve-env="${kept}" "$@"
  else
    sudo "$@"
  fi
}

install_system_packages() {
  local pkg_manager
  pkg_manager="$(detect_pkg_manager)"
  if [[ -z "${pkg_manager}" ]]; then
    echo "No supported package manager found for system packages." >&2
    exit 1
  fi
  case "${pkg_manager}" in
    apt-get)
      log "Running: sudo apt-get update"
      sudo_keeping_proxy apt-get update || return 1
      log "Running: sudo apt-get install -y $*"
      sudo_keeping_proxy apt-get install -y "$@" || return 1
      ;;
    dnf)
      log "Running: sudo dnf install -y $*"
      sudo_keeping_proxy dnf install -y "$@" || return 1
      ;;
    yum)
      log "Running: sudo yum install -y $*"
      sudo_keeping_proxy yum install -y "$@" || return 1
      ;;
    brew)
      log "Running: brew install $*"
      brew install "$@" || return 1
      ;;
    pacman)
      log "Running: sudo pacman -Sy --noconfirm $*"
      sudo_keeping_proxy pacman -Sy --noconfirm "$@" || return 1
      ;;
  esac
}

sync_project() {
  if [[ "${PROJECT_SYNCED}" == "1" ]]; then
    return
  fi
  install_repo_toolchains || return 1
  log "Synchronizing the locked production CLI dependency closure"
  if ! run_repo_cmd uv sync --locked --package perdura-cli --no-default-groups; then
    log "core_installed=false: dependency synchronization failed; review the dependency error above. Native build prerequisites may require ./scripts/install.sh --prepare-system or administrator preparation."
    return 1
  fi
  log "Writing Builtin declaration documents"
  if ! run_repo_cmd uv run --no-sync python -m perdura.infra.plugin.builtin_declaration_documents; then
    log "core_installed=false: writing the Builtin declaration documents failed after the dependencies were installed; review the error above, then rerun ./scripts/install.sh."
    return 1
  fi
  PROJECT_SYNCED=1
}

install_node() {
  install_repo_toolchains || return 1
  run_repo_cmd node --version || return 1
  run_repo_cmd npm --version || return 1
}

prepare_linux_sandbox() {
  local constructor_source="${REPO_ROOT}/packages/perdura/src/perdura/infra/runtime/sandbox/task_namespace_entry.py"
  local constructor_target=/usr/local/libexec/perdura/task-namespace-entry
  local profile_source="${REPO_ROOT}/scripts/perdura-task-namespace-entry.apparmor"
  local profile_target=/etc/apparmor.d/perdura-task-namespace-entry
  local restriction
  restriction=$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || true)
  if [[ "${restriction}" == "1" && -e "${profile_target}" ]] && ! cmp -s "${profile_source}" "${profile_target}"; then
    if ! grep -qx '# Perdura managed namespace constructor profile' "${profile_target}"; then
      echo "profile_conflict: ${profile_target} is not owned by Perdura" >&2
      return 1
    fi
  fi
  sudo install -D -o root -g root -m 0755 "${constructor_source}" "${constructor_target}" || return 1
  if [[ "${restriction}" == "1" ]]; then
    sudo install -o root -g root -m 0644 "${profile_source}" "${profile_target}" || return 1
    sudo apparmor_parser -r -W "${profile_target}" || return 1
    sudo grep -q '^perdura-task-namespace-entry ' /sys/kernel/security/apparmor/profiles || return 1
  fi
}

prepare_system() {
  case "$(detect_pkg_manager)" in
    apt-get) install_system_packages git bubblewrap util-linux iproute2 nftables python3 apparmor libxml2-dev libxslt1-dev zlib1g-dev ;;
    dnf|yum) install_system_packages git bubblewrap util-linux iproute nftables python3 libxml2-devel libxslt-devel zlib-devel ;;
    brew) install_system_packages git libxml2 libxslt zlib ;;
    pacman) install_system_packages git bubblewrap util-linux iproute2 nftables python libxml2 libxslt zlib ;;
    *) echo "No supported package manager; ask an administrator to prepare runtime and build prerequisites." >&2; return 1 ;;
  esac || return 1
  if [[ "$(uname -s)" == "Linux" && "$(detect_pkg_manager)" != "brew" ]]; then
    prepare_linux_sandbox || return 1
  fi
}

install_core() {
  install_repo_toolchains || return 1
  sync_project || return 1
}

install_dashboard() {
  if [[ "${SKIP_DASHBOARD}" == "1" ]]; then
    log "Skipping dashboard build (--skip-dashboard); build later with: npm ci && npm --workspace perdura-dashboard-web run build"
    return
  fi
  log "Installing dashboard dependencies"
  install_node || return 1
  run_repo_cmd npm ci || return 1
  run_repo_cmd npm --workspace perdura-dashboard-web run build || return 1
}

install_browser() {
  local instance_dir="$1"
  log "Installing browser dependencies"
  DEBUG=pw:install run_repo_cmd uv run --no-sync perdura --instance "${instance_dir}" plugin-deps install tool-browser || return 1
  PYTHONPATH="${instance_dir}/_instance/plugin-python" run_repo_cmd uv run --no-sync python -m perdura.infra.setup.playwright_runtime_probe --launch || return 1
}

select_local_cli() {
  local launcher="${UV_TOOL_BIN_DIR}/perdura"
  local repo_python="${REPO_ROOT}/.venv-production/bin/python"
  local synchronized_cli="${REPO_ROOT}/.venv-production/bin/perdura"
  local pending_launcher="${launcher}.pending.$$"
  [[ -x "${repo_python}" ]] || {
    echo "[scripts/install.sh:select_local_cli] synchronized checkout interpreter is missing or not executable; interpreter=${repo_python} checkout=${REPO_ROOT} launcher=${launcher}" >&2
    exit 1
  }
  [[ -x "${synchronized_cli}" ]] || {
    echo "[scripts/install.sh:select_local_cli] synchronized perdura-cli console script is missing or not executable; candidate=${synchronized_cli} checkout=${REPO_ROOT} launcher=${launcher}" >&2
    exit 1
  }
  "${repo_python}" - "${synchronized_cli}" "${REPO_ROOT}/apps/perdura-cli/pyproject.toml" <<'PY'
import sys
import tomllib
from importlib.metadata import entry_points
from pathlib import Path

candidate = Path(sys.argv[1])
metadata_path = Path(sys.argv[2])
document = tomllib.loads(metadata_path.read_text(encoding="utf-8"))
project = document.get("project")
if not isinstance(project, dict):
    raise SystemExit(
        "[scripts/install.sh:select_local_cli] CLI package metadata has no project table; "
        f"metadata={metadata_path} candidate={candidate}"
    )
scripts = project.get("scripts")
distribution_name = project.get("name")
if (
    not isinstance(distribution_name, str)
    or not isinstance(scripts, dict)
    or not isinstance(scripts.get("perdura"), str)
):
    raise SystemExit(
        "[scripts/install.sh:select_local_cli] CLI package metadata has no perdura script; "
        f"metadata={metadata_path} candidate={candidate} scripts={scripts!r}"
    )
matches = tuple(entry_points(group="console_scripts", name="perdura"))
observed = tuple(
    (entry_point.dist.name if entry_point.dist is not None else None, entry_point.value)
    for entry_point in matches
)
expected = ((distribution_name, scripts["perdura"]),)
if observed != expected:
    raise SystemExit(
        "[scripts/install.sh:select_local_cli] synchronized CLI metadata differs; "
        f"candidate={candidate} observed={observed!r} expected={expected!r}"
    )
PY
  if ! "${synchronized_cli}" --help >/dev/null; then
    echo "[scripts/install.sh:select_local_cli] synchronized perdura-cli console script failed its public help command; candidate=${synchronized_cli} checkout=${REPO_ROOT} launcher=${launcher}" >&2
    exit 1
  fi
  persist_tool_bin_path
  ensure_tool_bin_on_path
  mkdir -p "${UV_TOOL_BIN_DIR}"
  ln -s "${synchronized_cli}" "${pending_launcher}"
  mv -f "${pending_launcher}" "${launcher}"
  CLI_SELECTED=1
}

print_next_steps() {
  local instance_dir="$1"
  echo
  echo "Perdura: hand it off. It follows through."
  echo "Perdura install summary written to ${instance_dir}/runtime_status.json"
  echo "Status reads recorded installation checks; use Dashboard Recheck for a fresh capability report."
  if [[ -n "${SANDBOX_STATEMENT}" ]]; then
    echo
    echo "Sandbox: ${SANDBOX_STATEMENT}"
    if [[ -n "${SANDBOX_NEXT_ACTION}" ]]; then
      echo "Next: ${SANDBOX_NEXT_ACTION}"
    fi
    echo
  fi
  echo "Open a new terminal to load the selected CLI and uv paths, then run:"
  if [[ "${instance_dir}" == "${HOME}/.perdura" ]]; then
    echo "  perdura start"
    echo "  perdura status"
    echo "  perdura remote-access setup    # if you want private remote dashboard access"
    return
  fi
  local quoted_instance_dir
  printf -v quoted_instance_dir '%q' "${instance_dir}"
  echo "  PERDURA_INSTANCE_DIR=${quoted_instance_dir} perdura start"
  echo "  PERDURA_INSTANCE_DIR=${quoted_instance_dir} perdura status"
  echo "  PERDURA_INSTANCE_DIR=${quoted_instance_dir} perdura remote-access setup"
}

finish_source_install() {
  local exit_status="$1"
  if [[ -n "${MISE_RETRY_DIR}" ]]; then
    rm -f -- "${MISE_RETRY_DIR}/mise" || true
    rmdir -- "${MISE_RETRY_DIR}" || true
  fi
  if (( exit_status == 0 )); then
    return
  fi
  if [[ "${CLI_SELECTED}" == "1" ]]; then
    log "Validated CLI launcher selected at ${UV_TOOL_BIN_DIR}/perdura." >&2
  else
    log "CLI launcher selection was not changed." >&2
  fi
  log "The source checkout, .venv-production and Dashboard assets may already have changed; this installer does not roll them back." >&2
  log "Resolve the reported failure and rerun ./scripts/install.sh from this checkout." >&2
}

install_local_source() {
  local instance_dir
  if [[ "${PREPARE_SYSTEM}" == "1" ]] && ! prepare_system; then
    log "system_preparation=failed; dependency synchronization did not start."
    return 1
  fi
  install_core || return 1
  install_dashboard || return 1
  instance_dir="${PERDURA_INSTANCE_DIR}"
  if [[ "${instance_dir}" != /* ]]; then
    instance_dir="${REPO_ROOT}/${instance_dir}"
  fi
  ensure_instance_dir "${instance_dir}"
  select_local_cli
  log "core_installed=true"
  local preparation_rc=0
  if [[ "${WITH_BROWSER}" == "1" ]]; then
    if install_browser "${instance_dir}"; then
      log "browser_preparation=ready"
    else
      log "browser_preparation=failed; core_installed=true. Retry ./scripts/install.sh --with-browser."
      preparation_rc=1
    fi
  else
    log "browser_preparation=not_requested; prepare with ./scripts/install.sh --with-browser"
  fi

  cd "${REPO_ROOT}"
  set +e
  PERDURA_INSTANCE_DIR="${instance_dir}" "${REPO_ROOT}/.venv-production/bin/python" -c \
    'from perdura.infra.resource.dashboard_assets import DASHBOARD_ASSETS_DIR; from perdura.infra.setup.runtime_checks import main; raise SystemExit(main(dashboard_assets_dir=DASHBOARD_ASSETS_DIR))' \
    >"${instance_dir}/install_diagnostics.log" 2>&1
  local checks_rc=$?
  set -e
  while IFS= read -r diagnostic_line; do
    case "${diagnostic_line}" in
      sandbox=*) log "${diagnostic_line}" ;;
      sandbox_statement=*) SANDBOX_STATEMENT="${diagnostic_line#sandbox_statement=}" ;;
      sandbox_next_action=*) SANDBOX_NEXT_ACTION="${diagnostic_line#sandbox_next_action=}" ;;
    esac
  done < "${instance_dir}/install_diagnostics.log"

  if (( checks_rc != 0 )); then
    log "Runtime self-check failed (see ${instance_dir}/install_diagnostics.log)."
    tail -n 40 "${instance_dir}/install_diagnostics.log" | sed 's/^/[install] diagnostics: /' >&2
    log "core_installed=true. Selected CLI retained at ${UV_TOOL_BIN_DIR}/perdura; review the runtime diagnostics before starting the Host."
    return 1
  else
    log "Runtime self-check passed."
  fi

  echo
  print_next_steps "${instance_dir}"
  return "${preparation_rc}"
}

if ! command -v git >/dev/null 2>&1; then
  echo "git is required: the installer reads the checkout it installs. Install git, curl and ca-certificates, clone https://github.com/R0k1e/perdura-agent.git, then run ./scripts/install.sh." >&2
  exit 2
fi

if ! is_local_source_install; then
  echo "Install Perdura from a tracked source checkout." >&2
  echo "Clone https://github.com/R0k1e/perdura-agent.git, then run ./scripts/install.sh." >&2
  exit 2
fi

if [[ "$(id -u)" == "0" ]]; then
  echo "Run the installer as your ordinary user; --prepare-system elevates only package operations." >&2
  exit 1
fi
if ! command -v mise >/dev/null 2>&1 && ! command -v curl >/dev/null 2>&1; then
  echo "curl is required to install the toolchain. Install curl and ca-certificates, then rerun ./scripts/install.sh." >&2
  exit 1
fi
if [[ "${PREPARE_SYSTEM}" == "1" && "$(detect_pkg_manager)" != "brew" ]] && ! command -v sudo >/dev/null 2>&1; then
  echo "--prepare-system uses sudo, which is not installed. Install sudo and allow this user to use it, or ask an administrator to run the preparation." >&2
  exit 1
fi

log "Installing local source runtime"
# Before anything is written: the launcher directory, the scoped installer
# cache and the user-level Plugin declaration cache this installation fills.
record_created_home_directories \
  "${UV_TOOL_BIN_DIR}" \
  "${PERDURA_CACHE_DIR%/*}" \
  "${HOME}/.local/share"
trap 'finish_source_install "$?"' EXIT
install_local_source
log "Installation completed"
log "Restart any running Perdura Host before using this installation, then reload or update its Dashboard clients."
