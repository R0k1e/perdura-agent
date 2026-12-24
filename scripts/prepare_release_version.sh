#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DESKTOP_RELEASE_SCRIPT="${REPO_ROOT}/apps/dashboard-desktop/scripts/desktop_release.py"
CARGO_TOML_PATH="${REPO_ROOT}/apps/dashboard-desktop/src-tauri/Cargo.toml"
TAURI_CONF_PATH="${REPO_ROOT}/apps/dashboard-desktop/src-tauri/tauri.conf.json"

PYPROJECT_PATHS=(
  "packages/perdura/pyproject.toml"
  "packages/perdura-abi/pyproject.toml"
  "packages/perdura-sdk/pyproject.toml"
  "apps/perdura-cli/pyproject.toml"
)

TARGET_PATHS=(
  "packages/perdura/pyproject.toml"
  "packages/perdura-abi/pyproject.toml"
  "packages/perdura-sdk/pyproject.toml"
  "apps/perdura-cli/pyproject.toml"
  "apps/dashboard-desktop/src-tauri/Cargo.toml"
  "apps/dashboard-desktop/src-tauri/tauri.conf.json"
  "package-lock.json"
)
REQUIRED_RELEASE_BRANCH="main"

TAG_INPUT=""
DRY_RUN=0
SKIP_CI_WAIT=0
SKIP_TAG_PUSH=0
REMOTE_NAME="origin"
COMMIT_MESSAGE=""
CI_TIMEOUT_SECONDS=3600
CI_POLL_INTERVAL_SECONDS=15
REMOTE_REPO_SLUG=""

usage() {
  cat <<'EOF'
Prepare, commit, and push desktop release metadata from a git tag.

Usage:
  scripts/prepare_release_version.sh --tag <vX.Y.Z>
  scripts/prepare_release_version.sh --head-tag

Options:
  --tag <tag>             Use the provided release tag or raw version.
  --head-tag              Read the exact tag that points at HEAD via `git describe --exact-match --tags`.
  --remote <name>         Push remote name. Default: origin
  --commit-message <msg>  Override the commit message. Default: chore(release): prepare vX.Y.Z
  --skip-ci-wait          Push the branch but do not wait for `ci.yml` to pass on the new commit
  --skip-tag-push         Do not create or push the release tag
  --dry-run               Print the resolved version and commands without mutating files
  -h, --help              Show this help message.

What this script does:
  1. Resolves the release version from a tag like `v0.0.2` or `0.0.2`.
  2. Writes that version into all four Python distribution pyprojects.
  3. Syncs Tauri metadata from pyproject via `desktop_release.py sync-version`.
  4. Refreshes the root npm workspace lockfile.
  5. Requires the current branch to be `main`, commits only the release metadata files, and pushes `origin/main`.
  6. Waits for `.github/workflows/ci.yml` to pass on that commit, then pushes `vX.Y.Z`.
EOF
}

log() {
  printf '[prepare-release-version] %s\n' "$*"
}

die() {
  printf '[prepare-release-version] ERROR: %s\n' "$*" >&2
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "Missing required command: $1"
}

run_cmd() {
  "$@"
}

run_or_log() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '[prepare-release-version] DRY RUN:'
    for arg in "$@"; do
      printf ' %q' "${arg}"
    done
    printf '\n'
    return
  fi
  run_cmd "$@"
}

normalize_tag_to_version() {
  local raw_tag="$1"
  local normalized_tag="${raw_tag#v}"
  if [[ ! "${normalized_tag}" =~ ^[0-9]+\.[0-9]+\.[0-9]+([-.][0-9A-Za-z.]+)?$ ]]; then
    die "Unsupported release tag or version: ${raw_tag}. Expected vX.Y.Z or X.Y.Z."
  fi
  printf '%s' "${normalized_tag}"
}

update_pyproject_version() {
  local resolved_version="$1"
  local write_mode="$2"
  local relative_path
  for relative_path in "${PYPROJECT_PATHS[@]}"; do
    uv run python - "${REPO_ROOT}/${relative_path}" "${resolved_version}" "${write_mode}" <<'PY'
from __future__ import annotations

from pathlib import Path
import re
import sys
import tomllib

pyproject_path = Path(sys.argv[1])
resolved_version = sys.argv[2]
write_mode = sys.argv[3]

payload = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
current_version = str(payload["project"]["version"])
print(f"current={current_version}")
print(f"next={resolved_version}")

if write_mode != "write":
    raise SystemExit(0)

pattern = re.compile(r'^(version = ")([^"]+)(")$', re.MULTILINE)
source_text = pyproject_path.read_text(encoding="utf-8")
updated_text, replacements = pattern.subn(rf'\g<1>{resolved_version}\g<3>', source_text, count=1)
if replacements != 1:
    raise SystemExit("Expected exactly one project version assignment in pyproject.toml.")

pyproject_path.write_text(updated_text, encoding="utf-8")
PY
  done
}

run_release_sync() {
  uv run python "${DESKTOP_RELEASE_SCRIPT}" sync-version
}

run_release_verify() {
  local resolved_tag="$1"
  uv run python "${DESKTOP_RELEASE_SCRIPT}" verify-version --tag "${resolved_tag}"
}

sync_frontend_lockfile() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log "DRY RUN: (cd ${REPO_ROOT} && npm install --package-lock-only --workspaces)"
    return
  fi
  (
    cd "${REPO_ROOT}"
    npm install --package-lock-only --workspaces
  )
}

verify_target_files_exist() {
  local relative_path
  for relative_path in "${PYPROJECT_PATHS[@]}"; do
    [[ -f "${REPO_ROOT}/${relative_path}" ]] || die "pyproject.toml not found: ${REPO_ROOT}/${relative_path}"
  done
  [[ -f "${CARGO_TOML_PATH}" ]] || die "Cargo.toml not found: ${CARGO_TOML_PATH}"
  [[ -f "${TAURI_CONF_PATH}" ]] || die "tauri.conf.json not found: ${TAURI_CONF_PATH}"
}

resolve_remote_repo_slug() {
  local remote_url
  remote_url="$(git -C "${REPO_ROOT}" remote get-url "${REMOTE_NAME}")"
  [[ -n "${remote_url}" ]] || die "Could not resolve git remote URL for ${REMOTE_NAME}"
  uv run python - "${remote_url}" <<'PY'
from __future__ import annotations

import re
import sys

remote_url = sys.argv[1].strip()
patterns = (
    re.compile(r"^git@github\.com:(?P<slug>[^/]+/[^/.]+?)(?:\.git)?$"),
    re.compile(r"^https://github\.com/(?P<slug>[^/]+/[^/.]+?)(?:\.git)?$"),
    re.compile(r"^ssh://git@github\.com/(?P<slug>[^/]+/[^/.]+?)(?:\.git)?$"),
)
for pattern in patterns:
    match = pattern.match(remote_url)
    if match is not None:
        print(match.group("slug"))
        raise SystemExit(0)
raise SystemExit(f"Unsupported GitHub remote URL: {remote_url}")
PY
}

resolve_current_branch_name() {
  local current_branch
  current_branch="$(git -C "${REPO_ROOT}" branch --show-current)"
  [[ -n "${current_branch}" ]] || die "Could not determine the current git branch."
  printf '%s' "${current_branch}"
}

ensure_release_branch() {
  local current_branch="$1"
  [[ "${current_branch}" == "${REQUIRED_RELEASE_BRANCH}" ]] || die "Release preparation must run on ${REQUIRED_RELEASE_BRANCH}. Current branch: ${current_branch}."
}

ensure_clean_release_targets() {
  local status_output
  status_output="$(git -C "${REPO_ROOT}" status --short -- "${TARGET_PATHS[@]}")"
  [[ -z "${status_output}" ]] || die "Release target files already have pending changes. Commit or discard them before running this script."
}

verify_tag_absent() {
  local resolved_tag="$1"
  if git -C "${REPO_ROOT}" rev-parse --verify --quiet "refs/tags/${resolved_tag}" >/dev/null; then
    die "Local git tag already exists: ${resolved_tag}"
  fi
  if git -C "${REPO_ROOT}" ls-remote --exit-code --tags "${REMOTE_NAME}" "refs/tags/${resolved_tag}" >/dev/null 2>&1; then
    die "Remote git tag already exists: ${REMOTE_NAME}/${resolved_tag}"
  fi
}

commit_release_targets() {
  local resolved_tag="$1"
  local commit_message="$2"
  run_or_log git -C "${REPO_ROOT}" add -- "${TARGET_PATHS[@]}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    return
  fi
  git -C "${REPO_ROOT}" diff --cached --quiet -- "${TARGET_PATHS[@]}" && die "No staged release metadata changes to commit."
  git -C "${REPO_ROOT}" commit -m "${commit_message}"
  log "Created commit for ${resolved_tag}"
}

push_branch() {
  run_or_log git -C "${REPO_ROOT}" push "${REMOTE_NAME}" "HEAD:${REQUIRED_RELEASE_BRANCH}"
}

wait_for_ci_success() {
  local commit_sha="$1"
  local started_at
  started_at="$(date +%s)"
  log "Waiting for ci.yml to pass on commit ${commit_sha}"
  while true; do
    local now
    now="$(date +%s)"
    if (( now - started_at > CI_TIMEOUT_SECONDS )); then
      die "Timed out waiting for ci.yml to pass on commit ${commit_sha}"
    fi

    local run_payload
    run_payload="$(gh run list \
      --repo "${REMOTE_REPO_SLUG}" \
      --commit "${commit_sha}" \
      --workflow ci.yml \
      --event push \
      --json databaseId,status,conclusion \
      --limit 20 2>/dev/null || true)"
    if [[ -z "${run_payload}" || "${run_payload}" == "[]" ]]; then
      sleep "${CI_POLL_INTERVAL_SECONDS}"
      continue
    fi

    if RUN_PAYLOAD="${run_payload}" uv run python - <<'PY'
from __future__ import annotations

import json
import os

runs = json.loads(os.environ["RUN_PAYLOAD"])
if any(run["status"] == "completed" and run["conclusion"] == "success" for run in runs):
    raise SystemExit(0)
if any(run["status"] == "completed" and run["conclusion"] not in {"success", "skipped"} for run in runs):
    raise SystemExit(2)
raise SystemExit(1)
PY
    then
      log "ci.yml passed on commit ${commit_sha}"
      return
    fi

    local ci_status="$?"
    if [[ "${ci_status}" -eq 2 ]]; then
      die "ci.yml completed without success on commit ${commit_sha}"
    fi
    sleep "${CI_POLL_INTERVAL_SECONDS}"
  done
}

create_and_push_tag() {
  local resolved_tag="$1"
  local commit_sha="$2"
  run_or_log git -C "${REPO_ROOT}" tag -a "${resolved_tag}" -m "Release ${resolved_tag}" "${commit_sha}"
  run_or_log git -C "${REPO_ROOT}" push "${REMOTE_NAME}" "refs/tags/${resolved_tag}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag)
      [[ $# -ge 2 ]] || die "--tag requires a value"
      [[ -z "${TAG_INPUT}" ]] || die "Provide only one version source."
      TAG_INPUT="$2"
      shift 2
      ;;
    --head-tag)
      [[ -z "${TAG_INPUT}" ]] || die "Provide only one version source."
      TAG_INPUT="$(git -C "${REPO_ROOT}" describe --exact-match --tags)"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --remote)
      [[ $# -ge 2 ]] || die "--remote requires a value"
      REMOTE_NAME="$2"
      shift 2
      ;;
    --commit-message)
      [[ $# -ge 2 ]] || die "--commit-message requires a value"
      COMMIT_MESSAGE="$2"
      shift 2
      ;;
    --skip-ci-wait)
      SKIP_CI_WAIT=1
      shift
      ;;
    --skip-tag-push)
      SKIP_TAG_PUSH=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown argument: $1"
      ;;
  esac
done

[[ -n "${TAG_INPUT}" ]] || die "You must provide --tag <vX.Y.Z> or --head-tag."

require_command git
require_command uv
require_command gh
require_command npm

if [[ ! -f "${DESKTOP_RELEASE_SCRIPT}" ]]; then
  die "Desktop release script not found: ${DESKTOP_RELEASE_SCRIPT}"
fi

verify_target_files_exist

RESOLVED_VERSION="$(normalize_tag_to_version "${TAG_INPUT}")"
RESOLVED_TAG="v${RESOLVED_VERSION}"
CURRENT_BRANCH="$(resolve_current_branch_name)"
DEFAULT_COMMIT_MESSAGE="chore(release): prepare ${RESOLVED_TAG}"
FINAL_COMMIT_MESSAGE="${COMMIT_MESSAGE:-${DEFAULT_COMMIT_MESSAGE}}"

log "Resolved release tag: ${RESOLVED_TAG}"
log "Current branch: ${CURRENT_BRANCH}"
log "Release branch: ${REQUIRED_RELEASE_BRANCH}"

if [[ "${DRY_RUN}" -eq 1 ]]; then
  ensure_release_branch "${CURRENT_BRANCH}"
  update_pyproject_version "${RESOLVED_VERSION}" "preview"
  run_or_log uv run python "${DESKTOP_RELEASE_SCRIPT}" sync-version
  run_or_log uv run python "${DESKTOP_RELEASE_SCRIPT}" verify-version --tag "${RESOLVED_TAG}"
  sync_frontend_lockfile
  run_or_log git -C "${REPO_ROOT}" add -- "${TARGET_PATHS[@]}"
  log "DRY RUN: git -C ${REPO_ROOT} commit -m ${FINAL_COMMIT_MESSAGE@Q}"
  run_or_log git -C "${REPO_ROOT}" push "${REMOTE_NAME}" "HEAD:${REQUIRED_RELEASE_BRANCH}"
  if [[ "${SKIP_CI_WAIT}" -eq 0 ]]; then
    log "DRY RUN: wait for ci.yml success on the pushed commit"
  fi
  if [[ "${SKIP_TAG_PUSH}" -eq 0 ]]; then
    run_or_log git -C "${REPO_ROOT}" tag -a "${RESOLVED_TAG}" -m "Release ${RESOLVED_TAG}"
    run_or_log git -C "${REPO_ROOT}" push "${REMOTE_NAME}" "refs/tags/${RESOLVED_TAG}"
  fi
  exit 0
fi

ensure_release_branch "${CURRENT_BRANCH}"
ensure_clean_release_targets
verify_tag_absent "${RESOLVED_TAG}"
gh auth status >/dev/null 2>&1 || die "gh is not authenticated. Run: gh auth login"
REMOTE_REPO_SLUG="$(resolve_remote_repo_slug)"

update_pyproject_version "${RESOLVED_VERSION}" "write"
run_release_sync
run_release_verify "${RESOLVED_TAG}"
sync_frontend_lockfile
commit_release_targets "${RESOLVED_TAG}" "${FINAL_COMMIT_MESSAGE}"
COMMIT_SHA="$(git -C "${REPO_ROOT}" rev-parse HEAD)"
push_branch
if [[ "${SKIP_CI_WAIT}" -eq 0 ]]; then
  wait_for_ci_success "${COMMIT_SHA}"
fi
if [[ "${SKIP_TAG_PUSH}" -eq 0 ]]; then
  create_and_push_tag "${RESOLVED_TAG}" "${COMMIT_SHA}"
fi

log "Release version prepared and pushed: ${RESOLVED_TAG}"
