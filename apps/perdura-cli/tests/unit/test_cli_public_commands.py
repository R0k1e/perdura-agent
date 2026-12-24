from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path

import anyio
import pytest
import typer
from helpers.subprocess_environment import subprocess_environment
from perdura import __main__ as cli_entrypoint
from perdura.app.update_models import GuidedUpgradePlan, ProductUpdateSummary
from perdura.bootstrap.http_server import HostServed
from perdura.cli import app as cli
from perdura.cli.composition import serve_host
from perdura.cli.composition import startup as cli_startup
from perdura.cli.composition import status as cli_status
from perdura.cli.composition import update as cli_update
from perdura.cli.version_switch import SourceCheckout
from perdura.contracts.update_surface import (
    ProductUpdateStatus,
)
from perdura.infra.config.paths import (
    PerduraPaths,
    resolve_perdura_paths,
)
from perdura.plugins.builtin.litellm.metadata import METADATA as LITELLM_METADATA

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_ANSI_STYLE = re.compile(r"\x1b\[[0-9;]*m")


def _visible_help(text: str) -> str:
    return _ANSI_STYLE.sub("", text)


def _summary(status: ProductUpdateStatus) -> ProductUpdateSummary:
    return ProductUpdateSummary(
        current_product_version="1.0.0",
        current_backend_version="1.0.0",
        latest_product_version="2.0.0",
        status=status,
        detail="A test update is available.",
        guided_upgrade=GuidedUpgradePlan(
            title="Upgrade manually",
            summary="Use the documented upgrade path.",
            steps=("Back up the instance.", "Run the upgrade."),
            primary_command="perdura update --yes",
            primary_url="https://example.test/upgrade",
        ),
    )


def test_cli_help_invalid_command_and_status_are_publicly_stable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_entrypoint.main(["--help"]) == 0
    help_output = _visible_help(capsys.readouterr().out)
    registered = typer.main.get_command(cli.app)
    assert set(registered.commands) == {
        "dashboard",
        "api-token",
        "plugin-deps",
        "start",
        "stop",
        "run",
        "session",
        "export",
        "observe",
        "status",
        "update",
        "provider",
        "remote-access",
        "settings",
        "uninstall",
        "workspace",
        "context",
    }
    assert "--instance" in help_output

    assert cli_entrypoint.main(["export", "--help"]) == 0
    export_help = _visible_help(capsys.readouterr().out)
    assert "trajectory" in export_help
    assert "diagnose" in export_help

    assert cli_entrypoint.main(["missing-command"]) != 0

    assert cli_entrypoint.main(["acp-export", "--help"]) != 0
    assert cli_entrypoint.main(["diagnose", "--help"]) != 0

    ports: list[int | None] = []

    def capture_port(*, port: int | None) -> None:
        ports.append(port)
        raise typer.Exit(7)

    monkeypatch.setattr(cli_status, "read_cli_status_snapshot", capture_port)
    assert cli_entrypoint.main(["status", "--port", "8123"]) == 7
    assert ports == [8123]
    assert cli_entrypoint.main(["status", "--diagnose"]) != 0


def test_provider_set_help_exposes_the_complete_model_entry_without_run_effort(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_entrypoint.main(["provider", "set", "--help"]) == 0
    provider_help = _visible_help(capsys.readouterr().out)

    for option in (
        "--effort",
        "--stream",
        "--no-stream",
        "--context-window",
        "--input-price-per-1m",
        "--output-price-per-1m",
        "--args",
    ):
        assert option in provider_help

    assert cli_entrypoint.main(["run", "--help"]) == 0


def test_provider_set_help_lists_the_valid_protocol_names(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_entrypoint.main(["provider", "set", "--help"]) == 0
    words = set(re.findall(r"[a-z][a-z0-9-]*", _visible_help(capsys.readouterr().out)))

    assert set(LITELLM_METADATA.provider_names) <= words
    assert {"openai-codex", "claude-code"} <= words


def test_workspace_help_names_archive_restore_and_delete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_entrypoint.main(["workspace", "--help"]) == 0
    workspace_help = capsys.readouterr().out
    for command_name in ("list", "show", "archive", "restore", "delete"):
        assert command_name in workspace_help

    assert cli_entrypoint.main(["workspace", "list", "--help"]) == 0


def test_cli_resolves_global_instance_once_and_start_uses_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts: list[dict[str, object]] = []
    invocation_dir = tmp_path / "invocation"
    invocation_dir.mkdir()
    monkeypatch.chdir(invocation_dir)
    monkeypatch.setattr(
        cli_startup,
        "start_cli_application_host",
        lambda **options: starts.append(options) or 0,
    )

    assert (
        cli_entrypoint.main(
            [
                "--instance",
                "selected-instance",
                "start",
                "--port",
                "8124",
            ]
        )
        == 0
    )
    assert starts == [
        {
            "port": 8124,
            "stop_on_stdin_eof": False,
            "open_browser": True,
        }
    ]

    assert cli_entrypoint.main(["serve"]) != 0


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [((), "environment"), (("--port", "8124"), 8124)],
    ids=["environment-default", "explicit-port"],
)
def test_start_listens_on_the_environment_port_unless_one_is_chosen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: tuple[str, ...],
    expected: int | str,
) -> None:
    monkeypatch.setenv("PERDURA_DASHBOARD_PORT", "8137")
    served: list[int] = []
    monkeypatch.setattr(serve_host, "install_faulthandler", lambda: None)
    monkeypatch.setattr(
        serve_host, "launch_dashboard_when_ready", lambda *_args, **_options: None
    )

    def serve(_hosts: tuple[str, ...], **options: object) -> HostServed:
        port = options["port"]
        assert isinstance(port, int)
        served.append(port)
        return HostServed(report=None, restart=None)

    monkeypatch.setattr(serve_host, "run_server_on_hosts", serve)

    # The supervised Host child is what listens.
    code = cli_entrypoint.main(
        [
            "--instance",
            str(tmp_path / "instance"),
            "start",
            "--no-open",
            "--host-launch",
            "initial",
            *arguments,
        ]
    )

    assert code == 0
    assert served == [8137 if expected == "environment" else expected]


def test_start_attaches_to_a_running_host_instead_of_binding_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts: list[dict[str, object]] = []
    monkeypatch.setattr(cli_startup, "attach_to_running_host", lambda **_options: 0)
    monkeypatch.setattr(
        cli_startup,
        "start_cli_application_host",
        lambda **options: starts.append(options) or 0,
    )

    assert cli_entrypoint.main(["start", "--no-open"]) == 0
    assert starts == []


def test_start_refuses_a_version_mismatch_without_a_second_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(**_options: object) -> int:
        raise SystemExit(
            "Perdura 0.2.0 is already running (pid 101). "
            "Quit it before starting this version."
        )

    monkeypatch.setattr(cli_startup, "attach_to_running_host", refuse)
    with pytest.raises(SystemExit, match="already running"):
        cli_entrypoint.main(["start", "--no-open"])


def test_local_command_observes_the_bound_global_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_paths: list[PerduraPaths] = []

    def capture_status(*, port: int | None) -> None:
        del port
        observed_paths.append(resolve_perdura_paths())
        raise typer.Exit(0)

    monkeypatch.setattr(cli_status, "read_cli_status_snapshot", capture_status)

    assert (
        cli_entrypoint.main(["--instance", str(tmp_path / "instance"), "status"]) == 0
    )
    assert len(observed_paths) == 1
    assert observed_paths[0].instance_dir == tmp_path / "instance"


def test_cli_start_refuses_a_stdin_lifeline_that_is_not_a_pipe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts: list[dict[str, object]] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli_startup,
        "start_cli_application_host",
        lambda **options: starts.append(options) or 0,
    )
    regular_file = tmp_path / "stdin"
    regular_file.write_bytes(b"")
    saved_stdin = os.dup(0)
    with regular_file.open("rb") as replacement:
        os.dup2(replacement.fileno(), 0)
    try:
        with pytest.raises(SystemExit, match="--stop-on-stdin-eof"):
            cli_entrypoint.main(
                ["--instance", "instance", "start", "--stop-on-stdin-eof"]
            )
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)

    assert starts == []


def test_cli_start_passes_a_stdin_lifeline_on_to_the_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts: list[dict[str, object]] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli_startup,
        "start_cli_application_host",
        lambda **options: starts.append(options) or 0,
    )
    read_end, write_end = os.pipe()
    saved_stdin = os.dup(0)
    os.dup2(read_end, 0)
    os.close(read_end)
    try:
        assert (
            cli_entrypoint.main(
                ["--instance", "instance", "start", "--stop-on-stdin-eof"]
            )
            == 0
        )
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(write_end)

    assert [
        (start["stop_on_stdin_eof"], start["open_browser"]) for start in starts
    ] == [(True, True)]


def _checkout_plan(checkout: Path, *, git: str) -> cli_update.CliUpdatePlan:
    manifest = checkout / "packages" / "perdura" / "pyproject.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "[project]\nname = 'perdura'\nversion = '1.0.0'\n", encoding="utf-8"
    )
    bash = shutil.which("bash")
    if bash is None:
        raise RuntimeError("CLI update behavior test requires bash")
    return cli_update.CliUpdatePlan(
        label="test-update",
        summary="Execute the test update.",
        checkout=SourceCheckout(root=checkout, git=git, bash=bash),
    )


def _initialize_checkout(checkout: Path, *paths: str) -> None:
    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The fixed command table initializes, stages and makes an empty commit in the temporary fixture checkout; it never provisions a Python or Node environment.",
    )
    async def initialize() -> None:
        for command in (
            ("git", "init"),
            ("git", "add", *paths),
            (
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "Initial checkout",
            ),
        ):
            await anyio.run_process(
                command,
                cwd=checkout,
                env=subprocess_environment(),
            )

    anyio.run(initialize)


def test_cli_update_check_and_cancel_are_observable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("CLI update behavior test requires git")
    plan = _checkout_plan(tmp_path, git=git)
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "1.0.0")
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: _summary(ProductUpdateStatus.AVAILABLE),
    )
    monkeypatch.setattr(cli_update, "resolve_cli_update_plan", lambda: plan)

    assert cli_entrypoint.main(["update", "--check"]) == 0
    check_output = capsys.readouterr().out
    assert "Chosen path: test-update" in check_output

    monkeypatch.setattr(cli_update.typer, "confirm", lambda *_args, **_kwargs: False)
    assert cli_entrypoint.main(["update"]) == 1
    assert cli_entrypoint.main(["update", "--rollback"]) == 1


@pytest.mark.parametrize("options", [[], ["--check"]])
def test_current_installation_reports_status_without_upgrade_steps(
    options: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git = shutil.which("git")
    assert git is not None
    plan = _checkout_plan(tmp_path, git=git)
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "1.0.0")
    monkeypatch.setattr(cli_update, "installed_dashboard_issue", lambda: None)
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: _summary(ProductUpdateStatus.UP_TO_DATE).model_copy(
            update={"latest_product_version": "1.0.0"}
        ),
    )
    monkeypatch.setattr(cli_update, "resolve_cli_update_plan", lambda: plan)

    assert cli_entrypoint.main(["update", *options]) == 0
    output = capsys.readouterr().out
    assert "Status: up-to-date" in output
    assert "Chosen path:" not in output
    assert "Step 1:" not in output
    assert "Primary command:" not in output


def test_cli_update_check_unknown_exits_nonzero_without_an_upgrade_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    monkeypatch.setattr(cli_update, "resolve_cli_update_plan", lambda: None)
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "1.0.0")
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: _summary(ProductUpdateStatus.UNKNOWN),
    )

    assert cli_entrypoint.main(["update", "--check"]) == 1
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert lines[0].startswith("Current version:")
    assert lines[1].startswith("Latest version:")
    assert lines[2] == f"Status: {ProductUpdateStatus.UNKNOWN}"
    assert len(lines) == 4
    output = "\n".join(lines)
    assert "Chosen path:" not in output
    assert "Primary command:" not in output


def test_cli_update_check_unpublished_exits_zero_without_an_upgrade_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    monkeypatch.setattr(cli_update, "resolve_cli_update_plan", lambda: None)
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "0.1.0")
    unpublished = _summary(ProductUpdateStatus.UNPUBLISHED)
    unpublished = unpublished.model_copy(update={"latest_product_version": None})
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: unpublished,
    )

    assert cli_entrypoint.main(["update", "--check"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert lines[1] == "Latest version: none"
    assert lines[2] == f"Status: {ProductUpdateStatus.UNPUBLISHED}"
    assert len(lines) == 4
    output = "\n".join(lines)
    assert "Chosen path:" not in output
    assert "Primary command:" not in output


def test_source_update_uses_the_installer_interface_and_preserves_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    checkout = tmp_path / "source checkout"
    installer = checkout / "scripts/install.sh"
    installer.parent.mkdir(parents=True)
    repository_root = Path(__file__).resolve().parents[4]
    shutil.copy2(repository_root / "scripts/install.sh", installer)
    shutil.copy2(repository_root / "mise.toml", checkout / "mise.toml")

    _initialize_checkout(checkout, "scripts/install.sh")
    real_git = shutil.which("git")
    if real_git is None:
        raise RuntimeError("Source update behavior requires git")
    fixture_bin = tmp_path / "bin"
    fixture_bin.mkdir()
    git = fixture_bin / "git"
    git.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'if [[ "${3:-}" == "pull" ]]; then\n'
        '  printf "%s\\n" "$*" > "$PERDURA_UPDATE_GIT_LOG"\n'
        f'  exec {shlex.quote(real_git)} -C "$2" -c user.name=Test -c user.email=test@example.invalid commit --allow-empty -m Updated\n'
        "fi\n"
        f'exec {shlex.quote(real_git)} "$@"\n'
    )
    git.chmod(0o755)
    mise = fixture_bin / "mise"
    mise.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'if [[ "${1:-}" == "--version" ]]; then exit 0; fi\n'
        "printf 'installer toolchain progress\\n'\nprintf 'toolchain failed with fixture diagnostic\\n' >&2\nexit 46\n"
    )
    mise.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    git_log = tmp_path / "git-log"
    monkeypatch.setenv("PATH", f"{fixture_bin}:{os.environ['PATH']}")
    monkeypatch.setenv("PERDURA_UPDATE_GIT_LOG", str(git_log))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    package_manifest = checkout / "packages/perdura/pyproject.toml"
    package_manifest.parent.mkdir(parents=True, exist_ok=True)
    package_manifest.touch()
    monkeypatch.setattr(
        cli_update, "__file__", str(checkout / "apps/perdura-cli/app.py")
    )
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "1.0.0")
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: _summary(ProductUpdateStatus.AVAILABLE),
    )

    assert cli_entrypoint.main(["update", "--yes"]) == 1
    output = capfd.readouterr()
    assert "installer toolchain progress" in output.out
    assert "toolchain failed with fixture diagnostic" in output.err
    assert git_log.read_text().splitlines() == [
        f"-C {checkout.as_posix()} pull --ff-only"
    ]


def test_update_outside_a_checkout_uses_guided_instructions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_update, "__file__", "/outside-perdura-checkout/app.py")
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "1.0.0")
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: _summary(ProductUpdateStatus.AVAILABLE),
    )

    assert cli_entrypoint.main(["update", "--yes"]) == 1
    output = capsys.readouterr().out
    assert "Chosen path: guided-upgrade" in output
    assert "Upgrade manually" in output


def test_update_preserves_a_failed_step_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_git = shutil.which("git")
    if real_git is None:
        raise RuntimeError("Source update behavior requires git")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _initialize_checkout(checkout)
    failing_git = tmp_path / "git"
    failing_git.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "${3:-}" == "pull" ]]; then exit 46; fi\n'
        f'exec {shlex.quote(real_git)} "$@"\n'
    )
    failing_git.chmod(0o755)
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    plan = _checkout_plan(checkout, git=str(failing_git))
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "1.0.0")
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: _summary(ProductUpdateStatus.AVAILABLE),
    )
    monkeypatch.setattr(cli_update, "resolve_cli_update_plan", lambda: plan)

    assert cli_entrypoint.main(["update", "--yes"]) == 46
