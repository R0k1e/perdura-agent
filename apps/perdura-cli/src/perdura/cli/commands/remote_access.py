from __future__ import annotations

import typer
from perdura.cli.compositions import (
    REMOTE_ACCESS_DAEMON,
    REMOTE_ACCESS_LOGIN,
    REMOTE_ACCESS_SETUP,
    REMOTE_ACCESS_STATUS,
)
from perdura.cli.context import CliDependencies

_HELP_OPTION_NAMES = {"help_option_names": ["-h", "--help"]}

REMOTE_ACCESS_NO_SUDO_OPTION = typer.Option(
    False,
    "--no-sudo",
    help="Do not elevate with sudo for daemon startup or login commands.",
)

remote_access_app = typer.Typer(
    add_completion=False,
    context_settings=_HELP_OPTION_NAMES,
)


def _dependencies(context: typer.Context) -> CliDependencies:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("remote-access CLI dependencies are unavailable")
    return dependencies


@remote_access_app.command("status")
def remote_access_status_command(context: typer.Context) -> int:
    """Show the current private remote-access status."""
    return _dependencies(context).compositions.resolve(REMOTE_ACCESS_STATUS)()


@remote_access_app.command("daemon")
def remote_access_daemon_command(
    context: typer.Context,
    no_sudo: bool = REMOTE_ACCESS_NO_SUDO_OPTION,
) -> int:
    """Start the remote-access daemon without authorizing this device."""
    try:
        return _dependencies(context).compositions.resolve(REMOTE_ACCESS_DAEMON)(
            no_sudo=no_sudo
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


@remote_access_app.command("setup")
def remote_access_setup_command(
    context: typer.Context,
    no_sudo: bool = REMOTE_ACCESS_NO_SUDO_OPTION,
) -> int:
    """Start the remote-access daemon and authorize this device if needed."""
    try:
        return _dependencies(context).compositions.resolve(REMOTE_ACCESS_SETUP)(
            no_sudo=no_sudo
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


@remote_access_app.command("login")
def remote_access_login_command(
    context: typer.Context,
    no_sudo: bool = REMOTE_ACCESS_NO_SUDO_OPTION,
) -> int:
    """Run the remote-access login flow without restarting the server."""
    try:
        return _dependencies(context).compositions.resolve(REMOTE_ACCESS_LOGIN)(
            no_sudo=no_sudo
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
