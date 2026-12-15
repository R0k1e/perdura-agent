from __future__ import annotations

import atexit
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from isolated_user_home import DEVELOPER_TOOL_LOCATION_NAMES
from perdura.contracts.config.models import RuntimeCheckResult, RuntimeCheckStatus
from perdura.infra.config.host_environment import TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
from perdura.infra.config.paths import instance_runtime_status_path
from pydantic import TypeAdapter

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]


def _uv_boundary() -> tuple[dict[str, str], str, Path]:
    environment = subprocess_environment(
        also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
    )
    path = environment.get("PATH")
    if path is None:
        raise ValueError(
            "test_source_install_cli_entrypoint._uv_boundary: bounded host "
            "environment has no PATH"
        )
    executable_text = shutil.which("uv", path=path)
    if executable_text is None:
        raise ValueError(
            "test_source_install_cli_entrypoint._uv_boundary: uv executable is "
            f"unavailable; PATH={path!r}"
        )
    return environment, path, Path(executable_text).resolve()


# A sudo that resets the environment as sudo's env_reset does, keeping only the
# names --preserve-env lists and the fixture's own plumbing.
_RESETTING_SUDO = """kept=(PATH="${PATH}" HOME="${HOME}")
for name in $(compgen -e); do
  case "${name}" in PERDURA_TEST_*) kept+=("${name}=${!name}") ;; esac
done
if [[ "${1:-}" == --preserve-env=* ]]; then
  IFS=, read -r -a names <<< "${1#--preserve-env=}"
  for name in "${names[@]}"; do kept+=("${name}=${!name:-}"); done
  shift
fi
printf "sudo %s\\n" "$*" >> "${PERDURA_TEST_TOOL_LOG}"
exec env -i "${kept[@]}" "$@"
"""
_CALLER_PROXY = "http://proxy.invalid:3128"


def _write_fake_mise(
    bin_directory: Path, uv_executable: Path, *, sync_workspace: bool = False
) -> None:
    selected_bin = bin_directory / "selected"
    selected_bin.mkdir()
    mise = bin_directory / "mise"
    mise.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "--version" ]]; then
  printf 'mise test fixture\\n'
  exit 0
fi
if [[ "${1:-}" != "-C" ]]; then
  echo 'fixture requires explicit checkout' >&2
  exit 91
fi
checkout="$2"
shift 2
printf '%s\\n' "$*" >> "${PERDURA_TEST_TOOL_LOG}"
validate_tool() {
  local tool="${1%%@*}"
  local version="${1#*@}"
  case "${tool}" in python|uv|node) ;; *) exit 92 ;; esac
  local declared
  declared="$(awk -F'"' -v tool="${tool}" '$1 ~ "^" tool " = " { print $2 }' "${checkout}/mise.toml")"
  [[ -n "${declared}" && "${version}" == "${declared}" ]] || exit 93
}
case "${1:-}" in
  install)
    [[ "${PERDURA_TEST_TOOLCHAIN_EXIT:-0}" == "0" ]] || exit "${PERDURA_TEST_TOOLCHAIN_EXIT}"
    shift
    [[ "${1:-}" == "--yes" ]] || exit 94
    shift
    [[ "$#" -gt 0 ]] || exit 95
    for tool in "$@"; do validate_tool "${tool}"; done
    ;;
  which)
    [[ "${3:-}" == "--tool" ]] || exit 96
    validate_tool "$4"
    case "$2:$4" in
      python:python@*) printf '%s\\n' "${PERDURA_TEST_PYTHON}" ;;
      uv:uv@*|node:node@*|npm:node@*) printf '%s/%s\\n' "$(dirname "$0")/selected" "$2" ;;
      *) exit 97 ;;
    esac
    ;;
  *) echo 'fixture refuses unbounded tool execution' >&2; exit 98 ;;
esac
""",
        encoding="utf-8",
    )
    mise.chmod(0o755)
    uv = selected_bin / "uv"
    real_sync = (
        'if [[ "${1:-}" == "sync" ]]; then exec "${PERDURA_TEST_UV}" "$@"; fi\n'
        if sync_workspace
        else ""
    )
    uv.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
[[ "${UV_PYTHON:-}" == "${PERDURA_TEST_PYTHON}" ]] || exit 99
[[ "${UV_PROJECT_ENVIRONMENT:-}" == "${PWD}/.venv-production" ]] || exit 101
[[ -z "${VIRTUAL_ENV+x}" ]] || exit 102
printf 'uv %s\\n' "$*" >> "${PERDURA_TEST_TOOL_LOG}"
if [[ "${1:-}" == "sync" && "${PERDURA_TEST_SYNC_EXIT:-0}" != "0" ]]; then
  exit "${PERDURA_TEST_SYNC_EXIT}"
fi
if [[ "${1:-}" == "sync" && -n "${PERDURA_TEST_BREAK_CANDIDATE:-}" ]]; then
  printf '#!/usr/bin/env bash\nexit 47\n' > "${PERDURA_TEST_BREAK_CANDIDATE}"
fi
__SYNC_WORKSPACE_BRANCH__
if [[ "${1:-}" == "run" && "${2:-}" == "--no-sync" ]]; then
  set -- run "${@:3}"
fi
if [[ "${1:-}" == "run" && "${2:-}" == "python" && "${3:-}" == "-m" && "${4:-}" == "perdura.infra.plugin.builtin_declaration_documents" ]]; then
  exit "${PERDURA_TEST_DECLARATIONS_EXIT:-0}"
fi
if [[ "${1:-}" == "run" && "${2:-}" == "playwright" ]]; then
  exit "${PERDURA_TEST_BROWSER_EXIT:-0}"
fi
if [[ "${1:-}" == "run" && "${2:-}" == "python" && "${3:-}" == "-c" ]]; then
  exec "${PERDURA_TEST_PYTHON}" "${@:3}"
fi
""".replace("__SYNC_WORKSPACE_BRANCH__", real_sync),
        encoding="utf-8",
    )
    uv.chmod(0o755)
    for binary in ("node", "npm"):
        executable = selected_bin / binary
        executable.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
[[ "$(command -v node)" == "$(dirname "$0")/node" ]] || exit 100
printf '%s %s\\n' "${0##*/}" "$*" >> "${PERDURA_TEST_TOOL_LOG}"
if [[ "${0##*/}" == "node" ]]; then
  if [[ "${1:-}" == "--production-child" ]]; then
    [[ -z "${VIRTUAL_ENV+x}" ]] || exit 102
    "${PERDURA_TEST_UV}" run --no-sync python -c 'import os, pathlib, sys, portalocker; assert pathlib.Path(sys.prefix) == pathlib.Path.cwd() / ".venv-production"; assert os.environ.get("UV_PROJECT_ENVIRONMENT") == str(pathlib.Path.cwd() / ".venv-production")'
    printf 'production child verified\\n' >> "${PERDURA_TEST_TOOL_LOG}"
  fi
  exit "${PERDURA_TEST_NODE_EXIT:-0}"
fi
if [[ "$*" == "ci" ]]; then exit "${PERDURA_TEST_NPM_CI_EXIT:-0}"; fi
if [[ "$*" == "--workspace perdura-dashboard-web run build" ]]; then
  if [[ "${PERDURA_TEST_PRODUCTION_CHILD:-0}" == "1" ]]; then node --production-child; fi
  exit "${PERDURA_TEST_DASHBOARD_EXIT:-0}"
fi
""",
            encoding="utf-8",
        )
        executable.chmod(0o755)
    if not uv_executable.is_file():
        raise ValueError(
            "test_source_install_cli_entrypoint._write_fake_mise: uv executable "
            f"does not exist; path={uv_executable}"
        )


def _historical_launcher(path: Path, interpreter: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'#!/usr/bin/env bash\nset -euo pipefail\nexec "{interpreter}" -m perdura "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


@pytest.mark.parametrize("skip_dashboard", [False, True])
@pytest.mark.environment_install
def test_source_install_replaces_the_broken_module_wrapper_with_cli_entrypoint(
    tmp_path: Path,
    skip_dashboard: bool,
) -> None:
    checkout = _source_checkout(tmp_path)
    shutil.rmtree(checkout / ".venv-production")
    checkout_launcher = checkout / ".venv-production" / "bin" / "perdura"
    home = tmp_path / "home"
    user_launcher = home / ".local" / "bin" / "perdura"
    runtime_only = tmp_path / "runtime-only"
    runtime_namespace = (
        runtime_only / "lib" / "python3.13" / "site-packages" / "perdura"
    )
    host_environment, host_path, uv_executable = _uv_boundary()
    _clone_filtered_overlay(checkout)
    # A developer's own environment beside the checkout: the install must leave
    # it as it was. Its contents do not matter, only that they survive, so it is
    # an empty venv holding one development tool rather than a full sync.
    subprocess.run(
        (
            str(uv_executable),
            "venv",
            "--python",
            sys.executable,
            str(checkout / ".venv"),
        ),
        check=True,
        capture_output=True,
        text=True,
        env=host_environment,
    )
    development_tool = checkout / ".venv" / "bin" / "ruff"
    development_tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    development_tool.chmod(0o755)
    development_tool_before = development_tool.read_bytes()
    development_config = checkout / ".venv" / "pyvenv.cfg"
    development_config_before = development_config.read_bytes()
    cache_directory = subprocess.run(
        (str(uv_executable), "cache", "dir"),
        check=True,
        capture_output=True,
        text=True,
        env=host_environment,
    ).stdout.strip()
    subprocess.run(
        (str(uv_executable), "venv", "--python", "3.13", str(runtime_only)),
        check=True,
        capture_output=True,
        text=True,
        env=host_environment,
    )
    runtime_namespace.mkdir(parents=True, exist_ok=True)
    historical_interpreter = runtime_only / "bin" / "python"
    _historical_launcher(user_launcher, historical_interpreter)

    reported_failure = subprocess.run(
        (str(user_launcher), "--help"),
        check=False,
        capture_output=True,
        text=True,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            HOME=str(home),
        ),
    )
    assert reported_failure.returncode != 0
    assert "No module named perdura.__main__" in reported_failure.stderr

    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _write_fake_mise(fixture_bin, uv_executable, sync_workspace=True)
    install_environment = subprocess_environment(
        also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
        PATH=f"{fixture_bin}:{host_path}",
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
        PERDURA_TEST_UV=str(uv_executable),
        PERDURA_TEST_PYTHON=sys.executable,
        PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
        PERDURA_TEST_SYNC_WORKSPACE="1",
        PERDURA_TEST_PRODUCTION_CHILD="1",
        PLAYWRIGHT_BROWSERS_PATH=str(tmp_path / "unprepared-browsers"),
        UV_PROJECT_ENVIRONMENT=str(checkout / ".venv"),
        VIRTUAL_ENV=str(checkout / ".venv"),
        UV_CACHE_DIR=cache_directory,
    )
    installed = subprocess.run(
        (
            "bash",
            "scripts/install.sh",
            *(("--skip-dashboard",) if skip_dashboard else ()),
        ),
        cwd=checkout,
        check=False,
        capture_output=True,
        text=True,
        env=install_environment,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert development_tool.read_bytes() == development_tool_before
    assert development_config.read_bytes() == development_config_before
    declarations = tomllib.loads((REPOSITORY_ROOT / "mise.toml").read_text())["tools"]
    selected = ["python", "uv"] + ([] if skip_dashboard else ["node"])
    expected_install = "install --yes " + " ".join(
        f"{tool}@{declarations[tool]}" for tool in selected
    )
    operations = (tmp_path / "tool-log").read_text().splitlines()
    assert operations.count("production child verified") == (0 if skip_dashboard else 1)
    assert [line for line in operations if line.startswith("uv sync")] == [
        "uv sync --locked --package perdura-cli --no-default-groups"
    ]
    assert [line for line in operations if line.startswith("install ")] == [
        expected_install
    ]
    expected_binaries = {"python": "python", "uv": "uv"}
    if not skip_dashboard:
        expected_binaries.update(node="node", npm="node")
    assert {line for line in operations if line.startswith("which ")} == {
        f"which {binary} --tool {tool}@{declarations[tool]}"
        for binary, tool in expected_binaries.items()
    }

    status_path = instance_runtime_status_path(tmp_path / "instance")
    assert status_path.is_file(), installed.stdout + installed.stderr
    status = json.loads(status_path.read_text(encoding="utf-8"))
    checks = TypeAdapter(list[RuntimeCheckResult]).validate_python(status["checks"])
    by_name = {check.name: check for check in checks}
    assert by_name["core"].status is RuntimeCheckStatus.OK
    assert by_name["playwright"].status is RuntimeCheckStatus.OPTIONAL_UNAVAILABLE
    assert {
        "core",
        "python",
        "uv",
        "playwright",
        "sandbox",
        "dashboard-build",
        "instance-dir",
        "instance-store",
    } <= by_name.keys()
    expected_status = (
        "ok"
        if all(
            check.status
            in {RuntimeCheckStatus.OK, RuntimeCheckStatus.OPTIONAL_UNAVAILABLE}
            for check in checks
        )
        else "incomplete"
    )
    assert status["status"] == expected_status

    assert user_launcher.is_symlink()
    assert user_launcher.resolve() == checkout_launcher.resolve()
    help_result = subprocess.run(
        (str(user_launcher), "--help"),
        cwd=REPOSITORY_ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=install_environment,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    assert help_result.returncode == 0, help_result.stderr
    repeated = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        check=False,
        capture_output=True,
        text=True,
        env=install_environment,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert development_tool.read_bytes() == development_tool_before
    assert development_config.read_bytes() == development_config_before
    assert user_launcher.resolve() == checkout_launcher.resolve()


_SKELETON_LOCK = threading.Lock()
_SKELETON: Path | None = None
_OVERLAY_LOCK = threading.Lock()
_OVERLAY: Path | None = None
_OVERLAY_FILES = ("pyproject.toml", "uv.lock", "LICENSE")
_OVERLAY_DIRECTORIES = (
    "release",
    "apps/perdura-cli",
    "packages/perdura",
    "packages/perdura-abi",
    "packages/perdura-sdk",
)


def _clone_command(source: Path, destination: Path) -> tuple[str, ...]:
    """Clone a file or directory. The destination must not already exist."""

    if sys.platform == "darwin":
        return ("cp", "-cR", str(source), str(destination))
    return ("cp", "-a", "--reflink=auto", str(source), str(destination))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Clone one prepared checkout tree into a scenario's private directory; no dependency resolver runs.",
)
def _clone_tree(source: Path, destination: Path) -> None:
    if destination.exists():
        raise ValueError(
            "test_source_install_cli_entrypoint._clone_tree: destination exists; "
            f"path={destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        _clone_command(source, destination),
        check=True,
        capture_output=True,
        env=subprocess_environment(),
    )


def _forget_prepared_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Prepare one immutable source-install checkout with git init/add and a launcher stub; each scenario clones it.",
)
def _prepared_checkout_skeleton() -> Path:
    global _SKELETON
    with _SKELETON_LOCK:
        if _SKELETON is not None:
            return _SKELETON
        root = Path(tempfile.mkdtemp(prefix="perdura-source-install-skeleton-"))
        atexit.register(_forget_prepared_tree, root)
        checkout = root / "checkout"
        checkout.mkdir()
        for relative in (
            Path("packages/perdura/pyproject.toml"),
            Path("apps/perdura-cli/pyproject.toml"),
            Path("mise.toml"),
            Path("scripts/install.sh"),
            Path("scripts/perdura-task-namespace-entry.apparmor"),
            Path(
                "packages/perdura/src/perdura/infra/runtime/sandbox/task_namespace_entry.py"
            ),
        ):
            target = checkout / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPOSITORY_ROOT / relative, target)
        subprocess.run(
            ("git", "init"),
            cwd=checkout,
            check=True,
            capture_output=True,
            env=subprocess_environment(),
        )
        subprocess.run(
            ("git", "add", "scripts/install.sh"),
            cwd=checkout,
            check=True,
            capture_output=True,
            env=subprocess_environment(),
        )
        checkout_interpreter = checkout / ".venv-production" / "bin" / "python"
        checkout_interpreter.parent.mkdir(parents=True)
        checkout_interpreter.write_text(
            f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        checkout_interpreter.chmod(0o755)
        _SKELETON = checkout
        return checkout


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Prepare one filtered release and package tree; the wrapper scenario clones a private copy.",
)
def _prepared_filtered_overlay() -> Path:
    global _OVERLAY
    with _OVERLAY_LOCK:
        if _OVERLAY is not None:
            return _OVERLAY
        root = Path(tempfile.mkdtemp(prefix="perdura-source-install-overlay-"))
        atexit.register(_forget_prepared_tree, root)
        for relative in _OVERLAY_FILES:
            shutil.copy2(REPOSITORY_ROOT / relative, root / relative)
        ignored = shutil.ignore_patterns("tests", "__pycache__", "*.pyc")
        for relative in _OVERLAY_DIRECTORIES:
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                REPOSITORY_ROOT / relative,
                destination,
                ignore=ignored,
            )
        _OVERLAY = root
        return root


def _clone_filtered_overlay(checkout: Path) -> None:
    """Give one scenario the files its install reads, from the shared overlay."""

    overlay = _prepared_filtered_overlay()
    for relative in _OVERLAY_FILES:
        _clone_tree(overlay / relative, checkout / relative)
    for relative in _OVERLAY_DIRECTORIES:
        destination = checkout / relative
        if destination.exists():
            shutil.rmtree(destination)
        _clone_tree(overlay / relative, destination)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Clone the prepared source-install skeleton into one scenario's private checkout; no dependency resolver runs.",
)
def _source_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    _clone_tree(_prepared_checkout_skeleton(), checkout)
    return checkout


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_source_install_preserves_the_selected_launcher_when_cli_is_missing(
    tmp_path: Path,
) -> None:
    checkout = _source_checkout(tmp_path)
    home = tmp_path / "home"
    old_target = tmp_path / "old-perdura"
    old_target.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    old_target.chmod(0o755)
    user_launcher = home / ".local" / "bin" / "perdura"
    user_launcher.parent.mkdir(parents=True)
    user_launcher.symlink_to(old_target)
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)

    probe = subprocess.run(
        ("bash", "scripts/install.sh"),
        cwd=checkout,
        check=False,
        capture_output=True,
        text=True,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            UV_NO_SYNC="1",
        ),
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )

    assert probe.returncode != 0
    assert str(checkout / ".venv-production" / "bin" / "perdura") in probe.stderr
    assert user_launcher.is_symlink()
    assert user_launcher.resolve() == old_target.resolve()


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_source_install_diagnostic_failure_retains_the_selected_cli(
    tmp_path: Path,
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    home = tmp_path / "home"
    home.mkdir()
    instance = tmp_path / "instance"
    status_path = instance_runtime_status_path(instance)
    status_path.mkdir(parents=True)
    environment = subprocess_environment(
        also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
        PATH=f"{fixture_bin}:{host_path}",
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(instance),
        PERDURA_TEST_UV=str(uv_executable),
        PERDURA_TEST_PYTHON=sys.executable,
        PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
        PERDURA_TEST_SYNC_WORKSPACE="0",
        UV_NO_SYNC="1",
    )
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=environment,
    )
    diagnostic_log = instance / "install_diagnostics.log"
    assert "IsADirectoryError" in diagnostic_log.read_text()
    assert str(status_path) in diagnostic_log.read_text()
    assert result.returncode == 1, result.stdout + result.stderr
    assert str(diagnostic_log) in result.stdout
    assert "core_installed=true" in result.stdout
    launcher = home / ".local/bin/perdura"
    assert f"Selected CLI retained at {launcher}" in result.stdout
    completion_messages = [
        line for line in result.stdout.splitlines() if "Installation completed" in line
    ]
    assert completion_messages == []
    assert launcher.resolve() == candidate.resolve()
    help_result = subprocess.run(
        (str(launcher), "--help"),
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=environment,
    )
    assert help_result.returncode == 0, help_result.stderr


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_install_summary_states_how_jobs_will_run(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    statement = "statement-from-the-runtime-check"
    next_action = "next-action-from-the-runtime-check"
    interpreter = checkout / ".venv-production/bin/python"
    interpreter.write_text(
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "-c" ]]; then
  printf 'sandbox=unavailable reason=bwrap_not_found\\n'
  printf 'sandbox_statement={statement}\\n'
  printf 'sandbox_next_action={next_action}\\n'
  exit 0
fi
exec "{sys.executable}" "$@"
""",
        encoding="utf-8",
    )
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            UV_NO_SYNC="1",
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = result.stdout.partition("install summary written")[2]
    assert statement in summary
    assert next_action in summary


def _bounded_tool_directory(tmp_path: Path, *, without: set[str]) -> Path:
    tools = tmp_path / "bounded-tools"
    tools.mkdir()
    for name in {
        "awk",
        "bash",
        "cat",
        "curl",
        "dirname",
        "git",
        "grep",
        "id",
        "mkdir",
        "realpath",
        "sh",
        "uname",
    }.difference(without):
        executable = shutil.which(name)
        assert executable is not None
        (tools / name).symlink_to(executable)
    return tools


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Callers omit git, curl or sudo from the bounded tool directory; installer prerequisite refusal precedes downloads and package work.",
)
def _run_bounded_install(
    checkout: Path, tools: Path, home: Path, *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (str(tools / "bash"), "scripts/install.sh", *arguments),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(PATH=str(tools), HOME=str(home)),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Bounded PATH omits git, so prerequisite refusal precedes installer preparation.",
)
def test_a_missing_git_is_named_rather_than_asking_for_a_clone(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    tools = _bounded_tool_directory(tmp_path, without={"git"})
    result = _run_bounded_install(checkout, tools, tmp_path)
    assert result.returncode == 2
    assert "git" in result.stderr.split()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Bounded PATH omits curl, so prerequisite refusal precedes any download.",
)
def test_a_missing_curl_is_named_before_any_download(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    tools = _bounded_tool_directory(tmp_path, without={"curl"})
    result = _run_bounded_install(checkout, tools, tmp_path)
    assert result.returncode == 1
    assert "curl" in result.stderr.split()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Bounded PATH omits sudo; prerequisite refusal is observed before the recording apt-get can run.",
)
def test_system_preparation_names_a_missing_sudo_before_any_package_work(
    tmp_path: Path,
) -> None:
    checkout = _source_checkout(tmp_path)
    tools = _bounded_tool_directory(tmp_path, without=set())
    manager_log = tmp_path / "manager-log"
    manager = tools / "apt-get"
    manager.write_text(f'#!/bin/sh\necho "$@" >> "{manager_log}"\n')
    manager.chmod(0o755)
    result = _run_bounded_install(checkout, tools, tmp_path, "--prepare-system")
    assert result.returncode == 1
    assert "sudo" in result.stderr.replace(",", " ").split()
    assert not manager_log.exists()


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_a_failed_toolchain_download_ends_in_a_next_step(tmp_path: Path) -> None:
    checkout = _source_checkout(tmp_path)
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(tmp_path),
            PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
            PERDURA_TEST_TOOLCHAIN_EXIT="1",
        ),
    )
    assert result.returncode == 1
    for needed_name in ("github.com", "MISE_HTTP_TIMEOUT", "HTTPS_PROXY"):
        assert needed_name in result.stderr


@pytest.mark.parametrize("retry_accepts", [True, False])
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="A local bootstrap fixture installs a recording Mise that can accept or refuse the retried pinned tools.",
)
def test_source_install_retries_an_attestation_refusal_with_scoped_mise(
    tmp_path: Path, retry_accepts: bool
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production" / "bin" / "perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv" / "bin" / "perdura")
    home = tmp_path / "home"
    home.mkdir()
    old_bin = tmp_path / "old-bin"
    old_bin.mkdir()
    old_mise = old_bin / "mise"
    old_mise.write_text(
        '#!/bin/sh\nset -eu\nshift 2\nprintf "%s\\n" "$*" >> "$PERDURA_TEST_TOOL_LOG"\n'
        "echo 'GitHub artifact attestations verification failed' >&2\nexit 1\n",
        encoding="utf-8",
    )
    old_mise.chmod(0o755)
    old_contents = old_mise.read_bytes()
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    bootstrap = tmp_path / "bootstrap.sh"
    bootstrap.write_text(
        '#!/bin/sh\nset -eu\nprintf \'#!/bin/sh\\nexec "%s" "$@"\\n\' '
        '"$PERDURA_TEST_RECOVERY_MISE" > "$MISE_INSTALL_PATH"\n'
        'chmod 755 "$MISE_INSTALL_PATH"\n',
        encoding="utf-8",
    )
    tool_log = tmp_path / "tool-log"
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{old_bin}:{host_path}",
            HOME=str(home),
            MISE_INSTALL_URL=bootstrap.as_uri(),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tool_log),
            PERDURA_TEST_TOOLCHAIN_EXIT="0" if retry_accepts else "1",
            PERDURA_TEST_RECOVERY_MISE=str(fixture_bin / "mise"),
            UV_NO_SYNC="1",
        ),
    )
    assert old_mise.read_bytes() == old_contents
    assert not list((home / ".cache" / "perdura-install").glob("mise-retry.*"))
    declarations = tomllib.loads((checkout / "mise.toml").read_text())["tools"]
    expected = f"install --yes python@{declarations['python']} uv@{declarations['uv']}"
    assert [
        line
        for line in tool_log.read_text().splitlines()
        if line.startswith("install ")
    ] == [
        expected,
        expected,
    ]
    launcher = home / ".local" / "bin" / "perdura"
    if retry_accepts:
        assert result.returncode == 0, result.stdout + result.stderr
        assert launcher.resolve() == candidate.resolve()
    else:
        assert result.returncode != 0
        assert not launcher.exists()


@pytest.mark.parametrize(
    ("declaration", "version", "skip_dashboard", "succeeds"),
    [
        ("python", "3.13.fixture", False, True),
        ("uv", "0.12.fixture", True, True),
        ("node", "22.fixture", False, True),
        ("python", None, False, False),
        ("uv", "", True, False),
        ("node", None, False, False),
        ("node", None, True, True),
    ],
)
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_source_install_uses_declared_roles_and_preserves_existing_data(
    tmp_path: Path,
    declaration: str,
    version: str | None,
    skip_dashboard: bool,
    succeeds: bool,
) -> None:
    checkout = _source_checkout(tmp_path)
    manifest = checkout / "mise.toml"
    lines = manifest.read_text().splitlines()
    changed = [line for line in lines if not line.startswith(f"{declaration} = ")]
    if version is not None:
        changed.insert(1, f'{declaration} = "{version}"')
    manifest.write_text("\n".join(changed) + "\n")
    candidate = checkout / ".venv-production" / "bin" / "perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv" / "bin" / "perdura")
    home = tmp_path / "home"
    old_target = tmp_path / "old-perdura"
    old_target.write_text("#!/usr/bin/env bash\nexit 0\n")
    old_target.chmod(0o755)
    launcher = home / ".local" / "bin" / "perdura"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(old_target)
    instance = tmp_path / "instance"
    retained = instance / "contexts" / "existing" / "retained.bin"
    retained.parent.mkdir(parents=True)
    retained.write_bytes(b"existing context bytes")
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    tool_log = tmp_path / "tool-log"
    result = subprocess.run(
        (
            "bash",
            "scripts/install.sh",
            *(("--skip-dashboard",) if skip_dashboard else ()),
        ),
        cwd=checkout,
        check=False,
        capture_output=True,
        text=True,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(instance),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tool_log),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            UV_NO_SYNC="1",
        ),
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    assert retained.read_bytes() == b"existing context bytes"
    if succeeds:
        assert result.returncode == 0, result.stdout + result.stderr
        assert launcher.resolve() == candidate.resolve()
        declarations = tomllib.loads(manifest.read_text())["tools"]
        selected = ["python", "uv"] + ([] if skip_dashboard else ["node"])
        expected = "install --yes " + " ".join(
            f"{tool}@{declarations[tool]}" for tool in selected
        )
        assert tool_log.read_text().splitlines()[0] == expected
    else:
        assert result.returncode != 0
        assert f"Tool '{declaration}'" in result.stderr
        assert str(manifest) in result.stderr
        assert launcher.resolve() == old_target.resolve()


@pytest.mark.parametrize("browser_exit", [0, 37])
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_explicit_browser_preparation_preserves_installed_core(
    tmp_path: Path,
    browser_exit: int,
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard", "--with-browser"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            PERDURA_TEST_BROWSER_EXIT=str(browser_exit),
            UV_NO_SYNC="1",
        ),
    )
    assert result.returncode == (0 if browser_exit == 0 else 1), (
        result.stdout + result.stderr
    )
    assert (home / ".local/bin/perdura").resolve() == candidate.resolve()
    assert "core_installed=true" in result.stdout
    operations = (tmp_path / "tool-log").read_text().splitlines()
    assert [line for line in operations if line.startswith("uv sync")] == [
        "uv sync --locked --package perdura-cli --no-default-groups"
    ]
    assert "uv run --no-sync playwright install chromium" in operations
    if browser_exit == 0:
        assert "uv run --no-sync playwright install --list" in operations
        assert (
            "uv run --no-sync python -m perdura.infra.setup.playwright_runtime_probe --launch"
            in operations
        )


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_printed_install_commands_preserve_custom_instance_paths(
    tmp_path: Path,
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    home = tmp_path / "home"
    home.mkdir()
    instance = tmp_path / "instance 'quoted' $literal; echo injected"
    copied_log = tmp_path / "copied-commands"
    copied_cli = fixture_bin / "perdura"
    copied_cli.write_text(
        '#!/usr/bin/env bash\nset -euo pipefail\nprintf "%s\\n" "$PERDURA_INSTANCE_DIR" "$*" >> "$PERDURA_COPY_LOG"\n'
    )
    copied_cli.chmod(0o755)
    environment = subprocess_environment(
        also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
        PATH=f"{fixture_bin}:{host_path}",
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(instance),
        PERDURA_TEST_UV=str(uv_executable),
        PERDURA_TEST_PYTHON=sys.executable,
        PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
        PERDURA_TEST_SYNC_WORKSPACE="0",
        PERDURA_COPY_LOG=str(copied_log),
        UV_NO_SYNC="1",
    )
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=environment,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    commands = [
        line.strip()
        for line in result.stdout.splitlines()
        if line.startswith("  PERDURA_INSTANCE_DIR=")
    ]
    assert len(commands) == 3
    for command in commands:
        copied = subprocess.run(
            ("bash", "-c", command),
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            env=environment,
        )
        assert copied.returncode == 0, copied.stdout + copied.stderr
    assert copied_log.read_text().splitlines() == [
        str(instance),
        "start",
        str(instance),
        "status",
        str(instance),
        "remote-access setup",
    ]


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_failed_source_reinstall_describes_the_mutated_environment_and_repair(
    tmp_path: Path,
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.write_text("#!/usr/bin/env bash\nprintf 'prior core\\n'\n")
    candidate.chmod(0o755)
    home = tmp_path / "home"
    launcher = home / ".local/bin/perdura"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(candidate)
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    environment = subprocess_environment(
        also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
        PATH=f"{fixture_bin}:{host_path}",
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
        PERDURA_TEST_UV=str(uv_executable),
        PERDURA_TEST_PYTHON=sys.executable,
        PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
        PERDURA_TEST_SYNC_WORKSPACE="0",
        PERDURA_TEST_BREAK_CANDIDATE=str(candidate),
        PERDURA_TEST_DASHBOARD_EXIT="42",
        UV_NO_SYNC="1",
    )
    result = subprocess.run(
        ("bash", "scripts/install.sh"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=environment,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert launcher.resolve() == candidate.resolve()
    prior = subprocess.run(
        (str(launcher), "--help"),
        capture_output=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=environment,
    )
    assert prior.returncode == 47
    diagnostics = result.stdout + result.stderr
    assert "launcher selection" in diagnostics
    assert (
        "source checkout, .venv-production and Dashboard assets may already have changed"
        in diagnostics
    )
    assert "rerun ./scripts/install.sh" in diagnostics


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_default_install_never_invokes_optional_or_privileged_preparation(
    tmp_path: Path,
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    forbidden_log = tmp_path / "forbidden-operations"
    for command in ("sudo", "apt-get", "dnf", "yum", "pacman", "brew", "tailscale"):
        executable = fixture_bin / command
        executable.write_text(
            '#!/usr/bin/env bash\nprintf "%s\\n" "${0##*/}" >> "${PERDURA_TEST_FORBIDDEN_LOG}"\nexit 73\n'
        )
        executable.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        ("bash", "scripts/install.sh"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
            PERDURA_TEST_FORBIDDEN_LOG=str(forbidden_log),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            UV_NO_SYNC="1",
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observed = forbidden_log.read_text().splitlines() if forbidden_log.exists() else []
    assert observed == []
    operations = (tmp_path / "tool-log").read_text().splitlines()
    assert [line for line in operations if line.startswith("uv run")] == [
        "uv run --no-sync python -m perdura.infra.plugin.builtin_declaration_documents"
    ]
    assert (home / ".local/bin/perdura").resolve() == candidate.resolve()
    assert operations.index(
        "uv sync --locked --package perdura-cli --no-default-groups"
    ) < operations.index("npm ci")


@pytest.mark.parametrize("previous_core", [False, True])
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_explicit_system_preparation_failure_precedes_core_and_preserves_launcher(
    tmp_path: Path,
    previous_core: bool,
) -> None:
    checkout = _source_checkout(tmp_path)
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    sudo = fixture_bin / "sudo"
    sudo.write_text("#!/usr/bin/env bash\nexit 61\n")
    sudo.chmod(0o755)
    apt = fixture_bin / "apt-get"
    apt.write_text("#!/usr/bin/env bash\nexit 62\n")
    apt.chmod(0o755)
    home = tmp_path / "home"
    launcher = home / ".local/bin/perdura"
    old_target = tmp_path / "old-perdura"
    if previous_core:
        old_target.write_text("#!/usr/bin/env bash\nexit 0\n")
        old_target.chmod(0o755)
        launcher.parent.mkdir(parents=True)
        launcher.symlink_to(old_target)
    tool_log = tmp_path / "tool-log"
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--prepare-system", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tool_log),
            PERDURA_TEST_SYNC_WORKSPACE="0",
        ),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "system_preparation=failed" in result.stdout + result.stderr
    assert launcher.exists() is previous_core
    if previous_core:
        assert launcher.resolve() == old_target.resolve()
    operations = tool_log.read_text().splitlines() if tool_log.exists() else []
    assert operations == []


@pytest.mark.parametrize("restriction", ["0", "1", "absent"])
@pytest.mark.parametrize(
    ("manager", "packages"),
    [
        (
            "apt-get",
            "git bubblewrap util-linux iproute2 nftables python3 apparmor libxml2-dev libxslt1-dev zlib1g-dev",
        ),
        (
            "dnf",
            "git bubblewrap util-linux iproute nftables python3 libxml2-devel libxslt-devel zlib-devel",
        ),
        (
            "yum",
            "git bubblewrap util-linux iproute nftables python3 libxml2-devel libxslt-devel zlib-devel",
        ),
        (
            "pacman",
            "git bubblewrap util-linux iproute2 nftables python libxml2 libxslt zlib",
        ),
        ("brew", "git libxml2 libxslt zlib"),
    ],
)
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_explicit_system_preparation_succeeds_before_core_build(
    tmp_path: Path,
    manager: str,
    packages: str,
    restriction: str,
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, _host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    for command, body in (
        ("sudo", _RESETTING_SUDO),
        (
            manager,
            f'printf "{manager} %s\\n" "$*" >> "${{PERDURA_TEST_TOOL_LOG}}"\n'
            'printf "%s\\n" "${HTTPS_PROXY:-}" >> "${PERDURA_TEST_PROXY_LOG}"',
        ),
        ("install", 'printf "install %s\\n" "$*" >> "${PERDURA_TEST_TOOL_LOG}"'),
        ("uname", 'printf "Linux\\n"'),
        (
            "apparmor_parser",
            'printf "apparmor_parser %s\\n" "$*" >> "${PERDURA_TEST_TOOL_LOG}"',
        ),
        ("grep", 'printf "grep %s\\n" "$*" >> "${PERDURA_TEST_TOOL_LOG}"'),
        (
            "cat",
            'if [[ "${1:-}" == /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]]; then if [[ "${PERDURA_TEST_RESTRICTION}" == absent ]]; then exit 1; fi; printf "%s\\n" "${PERDURA_TEST_RESTRICTION}"; else exec /bin/cat "$@"; fi',
        ),
    ):
        executable = fixture_bin / command
        executable.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n")
        executable.chmod(0o755)
    for name in (
        "bash",
        "sh",
        "env",
        "git",
        "awk",
        "dirname",
        "mkdir",
        "ln",
        "chmod",
        "mktemp",
        "mv",
        "readlink",
        "sed",
        "rm",
    ):
        executable = shutil.which(name)
        assert executable is not None
        (fixture_bin / name).symlink_to(executable)
    home = tmp_path / "home"
    home.mkdir()
    tool_log = tmp_path / "tool-log"
    proxy_log = tmp_path / "proxy-log"
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--prepare-system"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=str(fixture_bin),
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tool_log),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            UV_NO_SYNC="1",
            PERDURA_TEST_RESTRICTION=restriction,
            PERDURA_TEST_PROXY_LOG=str(proxy_log),
            HTTPS_PROXY=_CALLER_PROXY,
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # Behind a proxy the package manager downloads through it, also under sudo.
    assert set(proxy_log.read_text().splitlines()) == {_CALLER_PROXY}
    operations = tool_log.read_text().splitlines()
    operation = f"{manager} " + (
        f"-Sy --noconfirm {packages}"
        if manager == "pacman"
        else f"install {packages}"
        if manager == "brew"
        else f"install -y {packages}"
    )
    expected = [operation] if manager == "brew" else [f"sudo {operation}", operation]
    if manager == "apt-get":
        expected = ["sudo apt-get update", "apt-get update", *expected]
    assert operations[: len(expected)] == expected
    assert operations.index(operation) < operations.index(
        "uv sync --locked --package perdura-cli --no-default-groups"
    )
    if manager != "brew":
        constructor_install = next(
            item for item in operations if item.startswith("install -D")
        )
        assert constructor_install.endswith(
            "/usr/local/libexec/perdura/task-namespace-entry"
        )
        assert (
            operations.index(operation)
            < operations.index(constructor_install)
            < operations.index(
                "uv sync --locked --package perdura-cli --no-default-groups"
            )
        )
    profile_installs = [
        item
        for item in operations
        if item.startswith("install -o root -g root -m 0644")
    ]
    if manager != "brew" and restriction == "1":
        assert len(profile_installs) == 1
        assert (
            "apparmor_parser -r -W /etc/apparmor.d/perdura-task-namespace-entry"
            in operations
        )
        assert (
            "grep -q ^perdura-task-namespace-entry  /sys/kernel/security/apparmor/profiles"
            in operations
        )
    else:
        assert profile_installs == []
    assert operations.index(
        "uv sync --locked --package perdura-cli --no-default-groups"
    ) < operations.index("npm ci")
    assert (home / ".local/bin/perdura").resolve() == candidate.resolve()


@pytest.mark.parametrize("previous_core", [False, True])
@pytest.mark.parametrize(
    "failure_stage",
    ["toolchain", "sync", "declarations", "node", "npm-ci", "dashboard"],
)
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_core_failure_preserves_the_selected_launcher_and_instance_data(
    tmp_path: Path, previous_core: bool, failure_stage: str
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    home = tmp_path / "home"
    home.mkdir()
    launcher = home / ".local/bin/perdura"
    old_target = tmp_path / "old-perdura"
    if previous_core:
        old_target.write_text("#!/usr/bin/env bash\nprintf 'prior core\\n'\n")
        old_target.chmod(0o755)
        launcher.parent.mkdir(parents=True)
        launcher.symlink_to(old_target)
    instance = tmp_path / "instance"
    retained = instance / "contexts/existing/retained.bin"
    retained.parent.mkdir(parents=True)
    retained.write_bytes(b"existing context bytes")
    tool_log = tmp_path / "tool-log"
    result = subprocess.run(
        ("bash", "scripts/install.sh"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(instance),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tool_log),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            PERDURA_TEST_TOOLCHAIN_EXIT="39" if failure_stage == "toolchain" else "0",
            PERDURA_TEST_SYNC_EXIT="41" if failure_stage == "sync" else "0",
            PERDURA_TEST_DECLARATIONS_EXIT=(
                "44" if failure_stage == "declarations" else "0"
            ),
            PERDURA_TEST_NODE_EXIT="43" if failure_stage == "node" else "0",
            PERDURA_TEST_NPM_CI_EXIT="59" if failure_stage == "npm-ci" else "0",
            PERDURA_TEST_DASHBOARD_EXIT="42" if failure_stage == "dashboard" else "0",
            UV_NO_SYNC="1",
        ),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert retained.read_bytes() == b"existing context bytes"
    if previous_core:
        assert launcher.is_symlink()
        assert launcher.resolve() == old_target.resolve()
        prior = subprocess.run(
            (str(launcher), "--help"),
            capture_output=True,
            text=True,
            check=False,
            env=subprocess_environment(),
        )
        assert prior.returncode == 0
        assert prior.stdout == "prior core\n"
    else:
        assert not launcher.exists()
        assert not launcher.is_symlink()
    operations = tool_log.read_text().splitlines()
    if failure_stage == "toolchain":
        assert not any(line.startswith(("uv ", "npm ")) for line in operations)
    elif failure_stage == "sync":
        assert (
            "uv sync --locked --package perdura-cli --no-default-groups" in operations
        )
        assert not any(line.startswith("npm ") for line in operations)
        assert "dependency synchronization failed" in result.stdout + result.stderr
    elif failure_stage == "declarations":
        assert not any(line.startswith("npm ") for line in operations)
        output = result.stdout + result.stderr
        assert "Builtin declaration documents failed" in output
        # The dependencies installed, so system preparation cannot be the cause.
        misleading_advice = "--prepare-system"
        assert misleading_advice not in output
    elif failure_stage == "dashboard":
        assert "npm --workspace perdura-dashboard-web run build" in operations
    elif failure_stage == "npm-ci":
        assert "npm ci" in operations
    else:
        assert "node --version" in operations


@pytest.mark.parametrize("shell_profile", [".profile", ".bash_profile", ".bash_login"])
@pytest.mark.parametrize("reinstall", [False, True])
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_new_shell_retains_the_selected_uv_and_refreshes_only_its_managed_path(
    tmp_path: Path, reinstall: bool, shell_profile: str
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    home = tmp_path / "user home 'quoted' $literal"
    home.mkdir()
    profile = home / shell_profile
    profile_target = home / "profile target"
    if reinstall:
        profile.symlink_to(profile_target)
    profile.write_text("export PERDURA_PROFILE_BEFORE=kept\n")
    profile.chmod(0o640)
    _, host_path, uv_executable = _uv_boundary()
    selected_uv = uv_executable
    for index in range(2 if reinstall else 1):
        if index:
            with profile.open("a") as stream:
                stream.write("export PERDURA_PROFILE_AFTER=kept\n")
            manifest = checkout / "mise.toml"
            lines = manifest.read_text().splitlines()
            manifest.write_text(
                "\n".join(
                    'uv = "0.12.fixture"' if line.startswith("uv = ") else line
                    for line in lines
                )
                + "\n"
            )
        fixture_bin = tmp_path / f"fixture tools-{index}"
        fixture_bin.mkdir()
        _write_fake_mise(fixture_bin, uv_executable)
        selected_uv = fixture_bin / "selected/uv"
        installed = subprocess.run(
            ("bash", "scripts/install.sh", "--skip-dashboard"),
            cwd=checkout,
            capture_output=True,
            text=True,
            check=False,
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            env=subprocess_environment(
                also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
                PATH=f"{fixture_bin}:{host_path}",
                HOME=str(home),
                PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
                PERDURA_TEST_UV=str(uv_executable),
                PERDURA_TEST_PYTHON=sys.executable,
                PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
                PERDURA_TEST_SYNC_WORKSPACE="0",
                UV_NO_SYNC="1",
            ),
        )
        assert installed.returncode == 0, installed.stdout + installed.stderr
    selected_uv.unlink()
    selected_uv.symlink_to(uv_executable)
    fresh = subprocess.run(
        (
            "/bin/bash",
            *(
                ("--noprofile", "--norc")
                if shell_profile == ".profile"
                else ("--login", "--norc")
            ),
            "-c",
            ('. "$HOME/.profile"; ' if shell_profile == ".profile" else "")
            + 'set -e; command -v uv; uv --version; printf "before=%s after=%s\\n" "$PERDURA_PROFILE_BEFORE" "${PERDURA_PROFILE_AFTER:-absent}"; command -v perdura; exec perdura --help',
        ),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            HOME=str(home), PATH="/usr/bin:/bin:/usr/sbin:/sbin"
        ),
    )
    assert fresh.returncode == 0, fresh.stdout + fresh.stderr
    assert fresh.stdout.splitlines()[0] == str(selected_uv)
    assert str(home / ".local/bin/perdura") in fresh.stdout.splitlines()
    assert f"before=kept after={'kept' if reinstall else 'absent'}" in fresh.stdout
    assert (home / ".local/bin/perdura").resolve() == candidate.resolve()
    assert stat.S_IMODE(profile.stat().st_mode) == 0o640
    assert profile.is_symlink() is reinstall
    if reinstall:
        assert profile.readlink() == profile_target
        assert profile.read_bytes().index(
            b"# <<< perdura tool path <<<"
        ) < profile.read_bytes().index(b"export PERDURA_PROFILE_AFTER=kept")
    assert not tuple(home.glob(".*.perdura-*"))


@pytest.mark.parametrize(
    "markers",
    (
        "# >>> perdura tool path >>>\nuser text after missing end\n",
        "# <<< perdura tool path <<<\nuser text after unmatched end\n",
        "# >>> perdura tool path >>>\n# >>> perdura tool path >>>\nuser text after nested start\n# <<< perdura tool path <<<\n",
    ),
)
@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="Fixture PATH selects fake mise/uv/npm; sync_workspace=False generates no real-sync branch, while launcher probes reuse the existing interpreter without synchronization.",
)
def test_damaged_managed_path_preserves_profile_bytes_and_prior_launcher(
    tmp_path: Path, markers: str
) -> None:
    checkout = _source_checkout(tmp_path)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.symlink_to(REPOSITORY_ROOT / ".venv/bin/perdura")
    home = tmp_path / "home"
    home.mkdir()
    profile = home / ".profile"
    original = f"user text before\n{markers}user text after\n".encode()
    profile.write_bytes(original)
    previous = tmp_path / "previous-cli"
    previous.write_text("#!/usr/bin/env bash\nexit 0\n")
    previous.chmod(0o755)
    launcher = home / ".local/bin/perdura"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(previous)
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, host_path, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    result = subprocess.run(
        ("bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(
            also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
            PATH=f"{fixture_bin}:{host_path}",
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
            PERDURA_TEST_UV=str(uv_executable),
            PERDURA_TEST_PYTHON=sys.executable,
            PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
            PERDURA_TEST_SYNC_WORKSPACE="0",
            UV_NO_SYNC="1",
        ),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Perdura PATH block" in result.stderr
    assert profile.read_bytes() == original
    assert launcher.is_symlink()
    assert launcher.resolve() == previous.resolve()


@pytest.mark.parametrize(
    "removed", ["--no-sudo", "--skip-system-deps", "--skip-remote-access"]
)
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Removed option parsing exits before preparation or mutation; the scratch HOME remains absent or empty.",
)
def test_removed_installer_options_refuse_before_mutation(
    tmp_path: Path, removed: str
) -> None:
    checkout = _source_checkout(tmp_path)
    home = tmp_path / "unused-home"
    result = subprocess.run(
        ("bash", "scripts/install.sh", removed),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=subprocess_environment(HOME=str(home)),
    )
    assert result.returncode == 2
    assert list(home.iterdir()) == [] if home.exists() else True


# A mise that lays out what a real one does in a home it was installed into: the
# tool versions with their backend records and version links, the installs
# index, shims, its state, its cache and the sigstore trust cache it verifies
# downloads with. It answers `where` and `which` for the versions it installed,
# and runs no tool: python and uv resolve to the test's own executables.
_LAYING_OUT_MISE = """#!/usr/bin/env bash
set -euo pipefail
data="${HOME}/.local/share/mise"
state="${HOME}/.local/state/mise"
if [[ "$(uname -s)" == "Darwin" ]]; then
  cache="${HOME}/Library/Caches/mise"
  sigstore="${HOME}/Library/Caches/dev.sigstore.sigstore-rust"
else
  cache="${HOME}/.cache/mise"
  sigstore="${HOME}/.cache/sigstore-rust"
fi
if [[ "${1:-}" == "--version" ]]; then
  printf 'mise test fixture\\n'
  exit 0
fi
[[ "${1:-}" == "-C" ]] || exit 91
shift 2
case "${1:-}" in
  install)
    [[ "${2:-}" == "--yes" ]] || exit 94
    shift 2
    mkdir -p "${data}/installs" "${data}/shims" "${cache}" "${sigstore}/tuf" \\
      "${state}/trusted-configs" "${state}/tracked-configs" "${state}/incomplete-installs"
    : > "${data}/installs/.mise-installs.toml"
    : > "${state}/trusted-configs/checkout"
    : > "${state}/tracked-configs.expiry-start"
    : > "${state}/incomplete-installs/.migrated"
    printf '{}\\n' > "${sigstore}/tuf/root.json"
    for spec in "$@"; do
      tool="${spec%%@*}"
      version="${spec#*@}"
      mkdir -p "${data}/installs/${tool}/${version}/bin" "${state}/incomplete-installs/${tool}"
      : > "${data}/installs/${tool}/${version}/bin/${tool}"
      printf 'backend = "core:%s"\\n' "${tool}" > "${data}/installs/${tool}/.mise.backend.toml"
      ln -sfn "./${version}" "${data}/installs/${tool}/latest"
      ln -sf "${HOME}/.local/bin/mise" "${data}/shims/${tool}"
      : > "${cache}/${tool}-${version}.tar.gz"
    done
    ;;
  where)
    printf '%s\\n' "${data}/installs/${2%%@*}/${2#*@}"
    ;;
  which)
    case "${2:-}" in
      python) printf '%s\\n' "${PERDURA_TEST_PYTHON}" ;;
      uv) printf '%s\\n' "${PERDURA_TEST_SELECTED_BIN}/uv" ;;
      *) exit 97 ;;
    esac
    ;;
  *) exit 98 ;;
esac
"""


def _home_tree(home: Path, *, without: Path) -> dict[Path, bytes | str]:
    """Every path under the home outside `without`: file bytes, a link target or a directory mark."""

    tree: dict[Path, bytes | str] = {}
    for path in sorted(home.rglob("*")):
        if path == without or path.is_relative_to(without):
            continue
        relative = path.relative_to(home)
        if path.is_symlink():
            tree[relative] = f"link:{path.readlink()}"
        elif path.is_dir():
            tree[relative] = "directory"
        else:
            tree[relative] = path.read_bytes()
    return tree


@local_launch_effect(
    LaunchEffect.RECORDING,
    reason="The installer downloads its mise from a file URL holding a fixture that lays out mise's files and runs no tool; fake uv and the existing interpreter stand in for synchronization; uninstall runs in the same scratch HOME.",
)
def test_uninstall_after_an_install_leaves_the_home_as_it_was(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshrc").write_text("alias ll='ls -l'\n", encoding="utf-8")
    (home / "notes.txt").write_text("mine\n", encoding="utf-8")
    checkout = home / "perdura-agent"
    before = _home_tree(home, without=checkout)
    _clone_tree(_prepared_checkout_skeleton(), checkout)
    candidate = checkout / ".venv-production/bin/perdura"
    candidate.write_text(
        f'#!/usr/bin/env bash\nexec "{REPOSITORY_ROOT / ".venv/bin/perdura"}" "$@"\n',
        encoding="utf-8",
    )
    candidate.chmod(0o755)
    fixture_bin = tmp_path / "fixture-bin"
    fixture_bin.mkdir()
    _, _, uv_executable = _uv_boundary()
    _write_fake_mise(fixture_bin, uv_executable)
    (fixture_bin / "mise").unlink()
    laying_out_mise = tmp_path / "mise-release" / "mise"
    laying_out_mise.parent.mkdir()
    laying_out_mise.write_text(_LAYING_OUT_MISE, encoding="utf-8")
    mise_installer = tmp_path / "mise-release" / "install.sh"
    mise_installer.write_text(
        '#!/bin/sh\nset -eu\nmkdir -p "$HOME/.local/bin"\n'
        f'cp "{laying_out_mise}" "$HOME/.local/bin/mise"\n'
        'chmod 0755 "$HOME/.local/bin/mise"\n',
        encoding="utf-8",
    )
    system_path = "/usr/bin:/bin:/usr/sbin:/sbin"
    assert shutil.which("mise", path=system_path) is None
    environment = subprocess_environment(
        PATH=system_path,
        HOME=str(home),
        MISE_INSTALL_URL=mise_installer.as_uri(),
        PERDURA_TEST_UV=str(uv_executable),
        PERDURA_TEST_PYTHON=sys.executable,
        PERDURA_TEST_SELECTED_BIN=str(fixture_bin / "selected"),
        PERDURA_TEST_TOOL_LOG=str(tmp_path / "tool-log"),
        UV_NO_SYNC="1",
    )
    # mise and its tools must find only the scratch home, never the developer's.
    for name in DEVELOPER_TOOL_LOCATION_NAMES:
        environment.pop(name, None)
    assert not [name for name in environment if name.startswith(("MISE_DATA", "XDG_"))]

    installed = subprocess.run(
        (shutil.which("bash") or "bash", "scripts/install.sh", "--skip-dashboard"),
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=environment,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert (home / ".local/bin/mise").is_file()
    assert (home / ".local/state/mise/trusted-configs").is_dir()

    removed = subprocess.run(
        (str(home / ".local/bin/perdura"), "uninstall", "--yes"),
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        env=environment,
    )

    assert removed.returncode == 0, removed.stdout + removed.stderr
    assert _home_tree(home, without=checkout) == before
    assert (checkout / "scripts/install.sh").is_file()
    kept = [line for line in removed.stdout.splitlines() if line.startswith("Keep: ")]
    assert [line for line in kept if str(checkout) in line] == kept != []


pytestmark = pytest.mark.contract_family("cli.public")
