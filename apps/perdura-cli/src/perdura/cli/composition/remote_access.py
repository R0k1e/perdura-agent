"""`perdura remote-access`: inspect and configure private-network access."""

from __future__ import annotations

from collections.abc import Callable

import anyio
import typer
from perdura.contracts.dashboard.backend import (
    RemoteAccessReasonKind,
    RemoteLoginPhase,
)
from perdura.infra.transport.remote_access.access import (
    ensure_remote_access_daemon,
    format_remote_access_diagnostic,
    observe_remote_access,
    render_remote_access_reason,
)
from perdura.infra.transport.remote_access.login import (
    RemoteLoginController,
    RemoteLoginState,
    build_tailscale_login_process_factory,
)

REMOTE_ACCESS_NO_SUDO_OPTION = typer.Option(
    False,
    "--no-sudo",
    help="Do not elevate with sudo for daemon startup or login commands.",
)

remote_access_app = typer.Typer(
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)


def print_remote_access_status() -> int:
    diagnostic = anyio.run(observe_remote_access)
    print(format_remote_access_diagnostic(diagnostic))
    if diagnostic.reason.kind is RemoteAccessReasonKind.DAEMON_READY:
        return 0
    return 1


def start_remote_access_daemon(*, no_sudo: bool) -> int:
    """Make the daemon answer, without waiting for device authorization.

    The installer's entry point: it must finish on its own, so it never opens
    a login session. Authorizing the device is `setup`.
    """

    async def operation() -> None:
        await ensure_remote_access_daemon(no_sudo=no_sudo)

    anyio.run(operation)
    # What to do next is the diagnostic's to say, not this command's: a daemon
    # that answers may still need a sign-in, and only the observation knows.
    print_remote_access_status()
    return 0


def setup_remote_access(*, no_sudo: bool) -> int:
    async def operation() -> None:
        await ensure_remote_access_daemon(no_sudo=no_sudo)
        await _run_login_session(no_sudo=no_sudo)

    anyio.run(operation)
    print_remote_access_status()
    return 0


def login_remote_access(*, no_sudo: bool) -> int:
    async def operation() -> None:
        await _run_login_session(no_sudo=no_sudo)

    anyio.run(operation)
    print_remote_access_status()
    return 0


async def _run_login_session(
    *,
    no_sudo: bool,
) -> None:
    async with anyio.create_task_group() as task_group:
        controller = RemoteLoginController(
            task_group=task_group,
            process_factory=build_tailscale_login_process_factory(no_sudo=no_sudo),
        )
        displayed_urls: set[str] = set()
        initial_state = await controller.start_login()
        _print_login_guidance(initial_state, displayed_urls)
        terminal_state = await controller.wait_for_completion()
        _print_login_guidance(terminal_state, displayed_urls)
        failure_message = _login_failure_message(terminal_state)
        task_group.cancel_scope.cancel()

    if failure_message:
        raise ValueError(failure_message)
    if terminal_state.phase is not RemoteLoginPhase.READY:
        raise ValueError(
            "perdura.cli.composition.remote_access._run_login_session: login did not reach a terminal "
            f"ready state; phase={terminal_state.phase.value!r}"
        )


def _print_login_guidance(
    state: RemoteLoginState,
    displayed_urls: set[str],
) -> None:
    login_url = state.login_url
    if login_url is None or login_url in displayed_urls:
        return
    print(f"Open this Tailscale login URL to authorize the device: {login_url}")
    displayed_urls.add(login_url)


def _login_failure_message(state: RemoteLoginState) -> str:
    if state.phase is not RemoteLoginPhase.FAILED:
        return ""
    if state.failure is not None:
        return render_remote_access_reason(state.failure)
    return (
        "perdura.cli.composition.remote_access._run_login_session: Tailscale login failed; "
        f"phase={state.phase.value!r}"
    )


def _exit_with_refusal(operation: Callable[..., int], *, no_sudo: bool) -> int:
    try:
        return operation(no_sudo=no_sudo)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


@remote_access_app.command("status")
def remote_access_status_command() -> int:
    """Show the current private remote-access status."""
    return print_remote_access_status()


@remote_access_app.command("daemon")
def remote_access_daemon_command(no_sudo: bool = REMOTE_ACCESS_NO_SUDO_OPTION) -> int:
    """Start the remote-access daemon without authorizing this device."""
    return _exit_with_refusal(start_remote_access_daemon, no_sudo=no_sudo)


@remote_access_app.command("setup")
def remote_access_setup_command(no_sudo: bool = REMOTE_ACCESS_NO_SUDO_OPTION) -> int:
    """Start the remote-access daemon and authorize this device if needed."""
    return _exit_with_refusal(setup_remote_access, no_sudo=no_sudo)


@remote_access_app.command("login")
def remote_access_login_command(no_sudo: bool = REMOTE_ACCESS_NO_SUDO_OPTION) -> int:
    """Run the remote-access login flow without restarting the server."""
    return _exit_with_refusal(login_remote_access, no_sudo=no_sudo)
