from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

import anyio
import anyio.to_thread
from loguru import logger
from perdura.contracts.dashboard.access import DEFAULT_DASHBOARD_PORT
from perdura.contracts.dashboard.backend import (
    RemoteAccessDiagnostic,
    RemoteAccessReason,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
    remote_access_diagnostic,
    remote_access_prerequisite_reason,
)
from perdura.infra.config.host_environment import (
    PERDURA_DASHBOARD_PORT_ENV,
)
from perdura.infra.transport.remote_access.command import run_limited_command
from perdura.infra.transport.remote_access.contracts import (
    LOCALHOST_IPV4,
    BindAccessScope,
)
from perdura.infra.transport.remote_access.login import (
    AuthenticationStateReader,
    RemoteLoginState,
    TailscaleAuthenticationState,
    login_state_from_observation,
    read_tailscale_authentication_state,
)
from pydantic import BaseModel, ConfigDict

_EXTERNAL_DAEMON_PROCESSES: set[subprocess.Popen[bytes]] = set()
_MACOS_TAILSCALE_APP = Path("/Applications/Tailscale.app")
_HOMEBREW_TAILSCALE_AGENT = "homebrew.mxcl.tailscale"
HOMEBREW_PRIVILEGED_START = "sudo brew services restart tailscale"
# A service manager answers within seconds. With sudo, a person first types a
# password.
_SETUP_COMMAND_TIMEOUT_SECONDS = 60.0
_PASSWORD_COMMAND_TIMEOUT_SECONDS = 300.0
_DAEMON_READY_TIMEOUT_SECONDS = 5.0
_DAEMON_READY_INTERVAL_SECONDS = 0.5

REMOTE_ACCESS_REASON_SENTENCES: Mapping[RemoteAccessReasonKind, str] = {
    RemoteAccessReasonKind.CLIENT_NOT_INSTALLED: (
        "Access from anywhere is not installed on this host."
    ),
    RemoteAccessReasonKind.DAEMON_NOT_RUNNING: (
        "Access from anywhere is installed but not running."
    ),
    RemoteAccessReasonKind.DEVICE_NOT_SIGNED_IN: (
        "This host is not signed in for access from anywhere."
    ),
    RemoteAccessReasonKind.DAEMON_READY: (
        "Access from anywhere is ready; turn it on in Dashboard Settings > Connection."
    ),
    RemoteAccessReasonKind.FUNNEL_AUTHORIZATION_REQUIRED: (
        "Authorize HTTPS with the link, then enable access from anywhere again."
    ),
    RemoteAccessReasonKind.DEVICE_AUTHORIZATION_REQUIRED: (
        "Authorize this device with the sign-in link."
    ),
    RemoteAccessReasonKind.LOGIN_START_FAILED: (
        "Sign-in for access from anywhere could not be started."
    ),
    RemoteAccessReasonKind.LOGIN_FAILED: "Sign-in for access from anywhere failed.",
    RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT: (
        "The HTTPS port is served by another target."
    ),
    RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE: (
        "Access-from-anywhere status could not be read. This computer may still be reachable."
    ),
    RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED: (
        "Access-from-anywhere status was not readable JSON. This computer may still be reachable."
    ),
    RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED: (
        "Enabling access from anywhere failed."
    ),
    RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY: (
        "The public address is not answering yet. This can take a few minutes."
    ),
    RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED: (
        "Turning off access from anywhere is not confirmed; this computer may still be public."
    ),
    RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT: (
        "The public address did not become ready. Check the connection and retry enabling access."
    ),
}


def render_remote_access_reason(reason: RemoteAccessReason) -> str:
    """Render one reason for an English-only surface (CLI output and logs).

    The sentence states the cause only; the command that resolves it lives in
    the diagnostic's guide. The detail is appended unchanged; it is external
    evidence, not copy.
    """

    sentence = REMOTE_ACCESS_REASON_SENTENCES[reason.kind]
    if reason.detail is None:
        return sentence
    return f"{sentence} {reason.detail}"


class BindHostSelection(BaseModel):
    model_config = ConfigDict(frozen=True)

    host: str
    scope: BindAccessScope
    dashboard_url: str
    warning: str | None = None


CommandProbe = Callable[[str], str | None]
SystemdProbe = Callable[[], bool]
GuiApplicationProbe = Callable[[], bool]
UserIdReader = Callable[[], int]
CommandRunner = Callable[[tuple[str, ...], bool], Awaitable[tuple[int, str, str]]]


def dashboard_ui_url(host: str, port: int | None) -> str:
    if port is None:
        return f"http://{host}/dashboard/ui"
    return f"http://{host}:{port}/dashboard/ui"


def command_path(command: str) -> str | None:
    return shutil.which(command)


def remote_access_client_installed() -> bool:
    return command_path("tailscale") is not None


def systemd_is_available() -> bool:
    return command_path("systemctl") is not None and os.path.isdir(
        "/run/systemd/system"
    )


def macos_tailscale_application_present() -> bool:
    """Whether the GUI application owns the daemon on this host.

    Its network extension answers the CLI without ever running a process named
    `tailscaled`, and its daemon must not be started or replaced through a
    Homebrew service.
    """

    return _MACOS_TAILSCALE_APP.is_dir()


async def observe_remote_access(
    *,
    command_probe: CommandProbe = command_path,
    status_reader: AuthenticationStateReader = read_tailscale_authentication_state,
) -> RemoteAccessDiagnostic:
    """Take one bounded observation and report what it blocks.

    For surfaces that hold no login session of their own — the CLI and the
    startup log. It reaches the same conclusion through the same two mappings
    the Dashboard projection uses: one observation becomes a session state,
    that state names the unmet prerequisite. An absent client is concluded
    without invoking anything; there is nothing to ask.
    """

    client_installed = command_probe("tailscale") is not None
    login_state = RemoteLoginState()
    if client_installed:
        login_state = login_state_from_observation(await status_reader(), login_state)
    unmet_prerequisite = remote_access_prerequisite_reason(
        client_installed=client_installed,
        login_phase=login_state.phase,
        login_failure=login_state.failure,
    )
    if unmet_prerequisite is not None:
        return remote_access_diagnostic(unmet_prerequisite)
    if login_state.phase is RemoteLoginPhase.IDLE:
        return remote_access_diagnostic(
            RemoteAccessReason(kind=RemoteAccessReasonKind.DEVICE_NOT_SIGNED_IN)
        )
    return remote_access_diagnostic(
        RemoteAccessReason(kind=RemoteAccessReasonKind.DAEMON_READY)
    )


def log_remote_access_prerequisite(login_state: RemoteLoginState) -> None:
    """Report what blocks remote access, from an observation already taken.

    Reads the same session state the Dashboard projects, so the startup log can
    never name a different cause than the surface does, and it costs no second
    CLI invocation.
    """

    unmet_prerequisite = remote_access_prerequisite_reason(
        client_installed=remote_access_client_installed(),
        login_phase=login_state.phase,
        login_failure=login_state.failure,
    )
    if unmet_prerequisite is None:
        logger.info("[remote-access] prerequisites are met")
        return
    if unmet_prerequisite.kind is RemoteAccessReasonKind.CLIENT_NOT_INSTALLED:
        # Remote access is optional; not having installed it is a normal state.
        logger.info(
            "[remote-access] {} Run `perdura remote-access setup` to enable it.",
            render_remote_access_reason(unmet_prerequisite),
        )
        return
    logger.warning(
        format_remote_access_diagnostic(remote_access_diagnostic(unmet_prerequisite))
    )


def dashboard_port_from_environment() -> int:
    return int(os.environ.get(PERDURA_DASHBOARD_PORT_ENV, str(DEFAULT_DASHBOARD_PORT)))


def format_remote_access_diagnostic(diagnostic: RemoteAccessDiagnostic) -> str:
    sentence = render_remote_access_reason(diagnostic.reason)
    if diagnostic.reason.kind is RemoteAccessReasonKind.DAEMON_READY:
        return f"Remote access prerequisites ready: {sentence}"
    lines = [
        f"Remote access unavailable: {sentence}",
    ]
    if diagnostic.guide:
        lines.append("Next actions:")
        lines.extend(f"  {action}" for action in diagnostic.guide)
    return "\n".join(lines)


def _tailscale_missing_error() -> ValueError:
    diagnostic = remote_access_diagnostic(
        RemoteAccessReason(kind=RemoteAccessReasonKind.CLIENT_NOT_INSTALLED)
    )
    return ValueError(format_remote_access_diagnostic(diagnostic))


async def _run_command(argv: tuple[str, ...], use_sudo: bool) -> tuple[int, str, str]:
    return await run_limited_command(
        ("sudo", *argv) if use_sudo else argv,
        timeout_seconds=(
            _PASSWORD_COMMAND_TIMEOUT_SECONDS
            if use_sudo
            else _SETUP_COMMAND_TIMEOUT_SECONDS
        ),
        name=" ".join(argv),
    )


async def _daemon_is_reachable(status_reader: AuthenticationStateReader) -> bool:
    observation = await status_reader()
    return observation.state in (
        TailscaleAuthenticationState.AUTHENTICATED,
        TailscaleAuthenticationState.NEEDS_LOGIN,
    )


def _daemon_start_failure(
    *,
    argv: tuple[str, ...],
    returncode: int,
    stdout: str,
    stderr: str,
) -> ValueError:
    return ValueError(
        "perdura.infra.transport.remote_access.access.ensure_remote_access_daemon: "
        f"failed to start remote access daemon; command={argv!r}, "
        f"returncode={returncode}, stdout={stdout!r}, stderr={stderr!r}"
    )


def _homebrew_requires_root_error() -> ValueError:
    return ValueError(
        "perdura.infra.transport.remote_access.access.ensure_remote_access_daemon: "
        "the Homebrew Tailscale service cannot start without root; tailscaled "
        "needs root to create its tun device, and Homebrew registers it as a "
        "user LaunchAgent that exits immediately without it; "
        f"run `{HOMEBREW_PRIVILEGED_START}` in a terminal"
    )


async def _start_homebrew_daemon(
    *,
    command_runner: CommandRunner,
    user_id: int,
    no_sudo: bool,
) -> None:
    """Start the Homebrew service, which on macOS is a privileged operation.

    `tailscaled` needs root to create its tun device. Homebrew's unprivileged
    `brew services start` registers it as a user LaunchAgent, which launchd
    then restarts forever while every attempt exits with "tailscaled requires
    root" — the service reports `error` and no unprivileged retry can change
    that. Only `sudo brew services` installs it as a system LaunchDaemon.

    A leftover user LaunchAgent from an earlier unprivileged attempt is booted
    out first: it does not need root, and leaving it registered keeps a failing
    unit competing with the privileged one.
    """

    if no_sudo:
        raise _homebrew_requires_root_error()
    await command_runner(
        ("launchctl", "bootout", f"gui/{user_id}/{_HOMEBREW_TAILSCALE_AGENT}"),
        False,
    )
    restart_argv = ("brew", "services", "restart", "tailscale")
    returncode, stdout, stderr = await command_runner(restart_argv, True)
    if returncode != 0:
        raise _daemon_start_failure(
            argv=restart_argv,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )


def _check_background_daemon(
    process: subprocess.Popen[bytes] | None, log_path: Path | None
) -> None:
    if process is None:
        return
    returncode = process.poll()
    if returncode is not None:
        raise ValueError(
            "perdura.infra.transport.remote_access.access."
            "ensure_remote_access_daemon: remote access daemon exited "
            f"before readiness; returncode={returncode}, log_path={str(log_path)!r}"
        )


async def _await_daemon_ready(
    status_reader: AuthenticationStateReader,
    *,
    timeout_seconds: float,
    background_process: subprocess.Popen[bytes] | None = None,
    log_path: Path | None = None,
) -> None:
    """Wait, bounded, for a started daemon to accept its first request.

    A service manager returns as soon as it has spawned the process, which is
    before the daemon's local socket exists. The wait is over the same
    reachability observation the rest of the system uses, so "started" and
    "answering" cannot disagree.
    """

    deadline = anyio.current_time() + timeout_seconds
    while True:
        _check_background_daemon(background_process, log_path)
        if await _daemon_is_reachable(status_reader):
            _check_background_daemon(background_process, log_path)
            return
        if anyio.current_time() >= deadline:
            log_detail = "" if log_path is None else f", log_path={str(log_path)!r}"
            raise ValueError(
                "perdura.infra.transport.remote_access.access."
                "ensure_remote_access_daemon: remote access daemon did not "
                f"answer after startup; timeout_seconds={timeout_seconds}, "
                f"interval_seconds={_DAEMON_READY_INTERVAL_SECONDS}{log_detail}"
            )
        await anyio.sleep(_DAEMON_READY_INTERVAL_SECONDS)


def _spawn_background_daemon(*, no_sudo: bool) -> tuple[subprocess.Popen[bytes], Path]:
    log_directory = Path(tempfile.mkdtemp(prefix="perdura-tailscaled-"))
    log_path = log_directory / "tailscaled.log"
    log_descriptor = os.open(
        log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    argv = ("tailscaled",) if no_sudo else ("sudo", "tailscaled")
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_descriptor,
            stderr=subprocess.STDOUT,
            shell=False,
            start_new_session=True,
        )
    except OSError as error:
        raise ValueError(
            "perdura.infra.transport.remote_access.access."
            "ensure_remote_access_daemon: failed to start remote access daemon; "
            f"command={argv!r}, log_path={str(log_path)!r}, reason={str(error)!r}"
        ) from error
    finally:
        os.close(log_descriptor)
    return process, log_path


def _stop_starting_daemon(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=1.0)


def _transfer_external_daemon(process: subprocess.Popen[bytes]) -> None:
    # External services outlive CLI/Host callers. Keep their handles for OS
    # reaping without enrolling them in workload shutdown.
    for previous in tuple(_EXTERNAL_DAEMON_PROCESSES):
        if previous.poll() is not None:
            _EXTERNAL_DAEMON_PROCESSES.discard(previous)
    if process.poll() is None:
        _EXTERNAL_DAEMON_PROCESSES.add(process)


async def ensure_remote_access_daemon(
    *,
    no_sudo: bool = False,
    command_probe: CommandProbe = command_path,
    systemd_probe: SystemdProbe = systemd_is_available,
    gui_application_probe: GuiApplicationProbe = macos_tailscale_application_present,
    user_id_reader: UserIdReader = os.getuid,
    command_runner: CommandRunner = _run_command,
    status_reader: AuthenticationStateReader = read_tailscale_authentication_state,
    ready_timeout_seconds: float = _DAEMON_READY_TIMEOUT_SECONDS,
) -> None:
    """Make the Tailscale daemon answer, or state exactly why it cannot.

    This is the only implementation of "start the daemon on this host": the
    Dashboard's Setup action, the CLI, and the installer all reach it.
    """

    if command_probe("tailscale") is None:
        raise _tailscale_missing_error()
    if await _daemon_is_reachable(status_reader):
        return
    if gui_application_probe():
        raise ValueError(
            "perdura.infra.transport.remote_access.access.ensure_remote_access_daemon: "
            "the Tailscale application owns the daemon on this host and is not "
            f"answering; open {_MACOS_TAILSCALE_APP.as_posix()} and sign in"
        )
    if systemd_probe():
        systemd_argv = ("systemctl", "enable", "--now", "tailscaled")
        returncode, stdout, stderr = await command_runner(systemd_argv, not no_sudo)
        if returncode != 0:
            raise _daemon_start_failure(
                argv=systemd_argv,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )
        await _await_daemon_ready(status_reader, timeout_seconds=ready_timeout_seconds)
        return
    if command_probe("brew") is not None:
        await _start_homebrew_daemon(
            command_runner=command_runner,
            user_id=user_id_reader(),
            no_sudo=no_sudo,
        )
        await _await_daemon_ready(status_reader, timeout_seconds=ready_timeout_seconds)
        return
    background_process, log_path = _spawn_background_daemon(no_sudo=no_sudo)
    try:
        await _await_daemon_ready(
            status_reader,
            timeout_seconds=ready_timeout_seconds,
            background_process=background_process,
            log_path=log_path,
        )
    except BaseException:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(_stop_starting_daemon, background_process)
        raise
    _transfer_external_daemon(background_process)


def select_bind_host(
    *,
    port: int,
) -> BindHostSelection:
    return BindHostSelection(
        host=LOCALHOST_IPV4,
        scope=BindAccessScope.LOCAL_ONLY,
        dashboard_url=dashboard_ui_url(LOCALHOST_IPV4, port),
        warning="Uvicorn is loopback-only; remote access is provided by Funnel.",
    )
