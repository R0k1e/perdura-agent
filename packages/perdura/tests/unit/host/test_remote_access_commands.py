from __future__ import annotations

import os
import signal
import stat
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import pytest
from anyio.abc import Process
from perdura.infra.transport.remote_access import access
from perdura.infra.transport.remote_access.access import (
    ensure_remote_access_daemon,
)
from perdura.infra.transport.remote_access.command import (
    run_limited_command,
    run_tailscale_command,
)
from perdura.infra.transport.remote_access.login import (
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
)

_UNREACHABLE = TailscaleAuthenticationObservation(
    state=TailscaleAuthenticationState.UNAVAILABLE,
    detail="failed to connect to local Tailscale daemon for /localapi/v0/status",
)
_ANSWERING = TailscaleAuthenticationObservation(
    state=TailscaleAuthenticationState.NEEDS_LOGIN
)


class _Host:
    """A host whose daemon starts answering once a start command succeeds."""

    def __init__(
        self,
        *,
        succeeding_commands: frozenset[tuple[str, ...]] = frozenset(),
        succeeds_every_command: bool = False,
        starts_answering: bool = True,
    ) -> None:
        self.commands: list[tuple[tuple[str, ...], bool]] = []
        self._succeeding = succeeding_commands
        self._succeeds_every_command = succeeds_every_command
        self._starts_answering = starts_answering
        self._answering = False

    async def read_status(self) -> TailscaleAuthenticationObservation:
        return _ANSWERING if self._answering else _UNREACHABLE

    async def run(self, argv: tuple[str, ...], use_sudo: bool) -> tuple[int, str, str]:
        self.commands.append((argv, use_sudo))
        if not self._succeeds_every_command and argv not in self._succeeding:
            return (1, "", f"{argv[0]}: refused")
        if self._starts_answering:
            self._answering = True
        return (0, "started", "")


def _installed(command: str) -> str | None:
    return f"/usr/bin/{command}"


def _only_tailscale_installed(command: str) -> str | None:
    return "/usr/bin/tailscale" if command == "tailscale" else None


def _reader(
    observation: TailscaleAuthenticationObservation,
) -> Callable[[], Awaitable[TailscaleAuthenticationObservation]]:
    async def read() -> TailscaleAuthenticationObservation:
        return observation

    return read


async def test_tailscale_command_timeout_preserves_partial_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_process = anyio.open_process

    async def open_ready(argv: list[str], **streams: int) -> Process:
        process = await open_process(argv, **streams)
        assert process.stdout is not None
        assert await process.stdout.receive() == b"ready"
        return process

    monkeypatch.setattr(anyio, "open_process", open_ready)
    returncode, _stdout, stderr = await run_tailscale_command(
        (
            "sh",
            "-c",
            "printf '%s' 'authorize at https://login.tailscale.com/a/serve' >&2; printf ready; exec sleep 600",
        ),
        timeout_seconds=0.01,
    )

    assert returncode == 124
    assert "https://login.tailscale.com/a/serve" in stderr
    assert "timed out after 0.01s" in stderr


@pytest.mark.parametrize("belongs_to_root", [False, True])
async def test_a_command_that_ignores_the_request_to_stop_does_not_hold_the_caller(
    monkeypatch: pytest.MonkeyPatch, belongs_to_root: bool
) -> None:
    open_process = anyio.open_process
    opened: list[Process] = []

    def refuse() -> None:
        raise PermissionError(1, "Operation not permitted")

    async def open_deaf(argv: list[str], **streams: int) -> Process:
        process = await open_process(argv, **streams)
        opened.append(process)
        assert process.stdout is not None
        assert await process.stdout.receive() == b"ready"
        if belongs_to_root:
            monkeypatch.setattr(process, "terminate", refuse)
            monkeypatch.setattr(process, "kill", refuse)
        return process

    monkeypatch.setattr(anyio, "open_process", open_deaf)
    returncode, _stdout, stderr = await run_limited_command(
        ("sh", "-c", "trap '' TERM; printf ready; exec sleep 600"),
        timeout_seconds=0.01,
        name="brew services restart tailscale",
    )

    [process] = opened
    assert returncode == 124
    assert "brew services restart tailscale timed out" in stderr
    if belongs_to_root:
        assert f"still running, pid {process.pid}" in stderr
        assert process.returncode is None
        os.kill(process.pid, signal.SIGKILL)
        await process.wait()
    else:
        assert "still running" not in stderr
        assert process.returncode == -signal.SIGKILL


async def test_a_command_that_asks_for_a_password_gets_time_to_type_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limits: list[float] = []

    async def refuse(
        argv: tuple[str, ...], *, timeout_seconds: float, name: str
    ) -> tuple[int, str, str]:
        limits.append(timeout_seconds)
        return (1, "", f"{name}: refused; argv={argv!r}")

    monkeypatch.setattr(access, "run_limited_command", refuse)
    for no_sudo in (True, False):
        with pytest.raises(ValueError, match="failed to start remote access daemon"):
            await ensure_remote_access_daemon(
                no_sudo=no_sudo,
                command_probe=_installed,
                systemd_probe=lambda: True,
                gui_application_probe=lambda: False,
                status_reader=_reader(_UNREACHABLE),
            )

    without_password, with_password = limits
    assert with_password > without_password


async def test_an_answering_daemon_is_left_alone() -> None:
    host = _Host()

    await ensure_remote_access_daemon(
        command_probe=_installed,
        systemd_probe=lambda: True,
        gui_application_probe=lambda: False,
        user_id_reader=lambda: 501,
        command_runner=host.run,
        status_reader=_reader(_ANSWERING),
    )

    assert host.commands == []


async def test_systemd_start_does_not_open_a_login_session() -> None:
    systemd_argv = ("systemctl", "enable", "--now", "tailscaled")
    host = _Host(succeeding_commands=frozenset({systemd_argv}))

    await ensure_remote_access_daemon(
        command_probe=_installed,
        systemd_probe=lambda: True,
        gui_application_probe=lambda: False,
        user_id_reader=lambda: 501,
        command_runner=host.run,
        status_reader=host.read_status,
    )

    assert host.commands == [(systemd_argv, True)]


async def test_homebrew_start_is_privileged_and_clears_the_user_agent_first() -> None:
    """tailscaled needs root, so the Homebrew service must be a system daemon.

    An unprivileged `brew services start` registers a user LaunchAgent that
    exits with "tailscaled requires root" and is restarted by launchd forever;
    the reference host accumulated 7115 such lines. Booting that agent out
    needs no root, and only the privileged restart installs the system daemon.
    """

    restart_argv = ("brew", "services", "restart", "tailscale")
    host = _Host(succeeding_commands=frozenset({restart_argv}))

    await ensure_remote_access_daemon(
        command_probe=_installed,
        systemd_probe=lambda: False,
        gui_application_probe=lambda: False,
        user_id_reader=lambda: 501,
        command_runner=host.run,
        status_reader=host.read_status,
    )

    assert host.commands == [
        (("launchctl", "bootout", "gui/501/homebrew.mxcl.tailscale"), False),
        (restart_argv, True),
    ]


async def test_homebrew_start_refuses_to_pretend_it_can_work_without_root() -> None:
    """The Dashboard's Setup action runs unprivileged and cannot get root.

    Attempting the start anyway would spend the readiness budget and then
    report a timeout, telling the operator nothing about what to do.
    """

    host = _Host()

    with pytest.raises(ValueError, match="cannot start without root") as err:
        await ensure_remote_access_daemon(
            no_sudo=True,
            command_probe=_installed,
            systemd_probe=lambda: False,
            gui_application_probe=lambda: False,
            user_id_reader=lambda: 501,
            command_runner=host.run,
            status_reader=host.read_status,
        )

    assert host.commands == []
    assert "sudo brew services restart tailscale" in str(err.value)


async def test_homebrew_failure_names_the_command_and_its_output() -> None:
    host = _Host()

    with pytest.raises(ValueError, match="failed to start remote access daemon") as err:
        await ensure_remote_access_daemon(
            command_probe=_installed,
            systemd_probe=lambda: False,
            gui_application_probe=lambda: False,
            user_id_reader=lambda: 501,
            command_runner=host.run,
            status_reader=host.read_status,
        )

    message = str(err.value)
    assert "brew" in message
    assert "returncode=1" in message
    assert "refused" in message


async def test_the_gui_application_owns_its_daemon_and_no_service_is_touched() -> None:
    host = _Host()

    with pytest.raises(ValueError, match="Tailscale application owns the daemon"):
        await ensure_remote_access_daemon(
            command_probe=_installed,
            systemd_probe=lambda: False,
            gui_application_probe=lambda: True,
            user_id_reader=lambda: 501,
            command_runner=host.run,
            status_reader=host.read_status,
        )

    assert host.commands == []


async def test_a_start_that_never_answers_is_a_failure_not_a_success() -> None:
    systemd_argv = ("systemctl", "enable", "--now", "tailscaled")
    host = _Host(
        succeeding_commands=frozenset({systemd_argv}),
        starts_answering=False,
    )

    with pytest.raises(ValueError, match="did not answer after startup"):
        await ensure_remote_access_daemon(
            command_probe=_installed,
            systemd_probe=lambda: True,
            gui_application_probe=lambda: False,
            user_id_reader=lambda: 501,
            command_runner=host.run,
            status_reader=host.read_status,
            ready_timeout_seconds=0.01,
        )


class _DaemonProcess:
    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode
        self.terminated = False
        self.reaped = False

    def poll(self) -> int | None:
        if self.returncode is not None:
            self.reaped = True
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout: float) -> int:
        del timeout
        self.reaped = True
        return 0 if self.returncode is None else self.returncode


@pytest.mark.parametrize("no_sudo", [False, True])
async def test_a_host_without_a_service_manager_starts_the_daemon_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sudo: bool
) -> None:
    host = _Host(succeeds_every_command=True)
    process = _DaemonProcess()
    calls: list[tuple[str, ...]] = []

    def spawn(
        argv: tuple[str, ...],
        *,
        stdin: int,
        stdout: int,
        stderr: int,
        shell: bool,
        start_new_session: bool,
    ) -> _DaemonProcess:
        calls.append(argv)
        assert stdin == subprocess.DEVNULL
        assert stderr == subprocess.STDOUT
        assert shell is False
        assert start_new_session is True
        assert stat.S_IMODE(os.fstat(stdout).st_mode) == 0o600
        host._answering = True
        return process

    monkeypatch.setattr(access.subprocess, "Popen", spawn)
    monkeypatch.setattr(access.tempfile, "tempdir", str(tmp_path))

    await ensure_remote_access_daemon(
        no_sudo=no_sudo,
        command_probe=_only_tailscale_installed,
        systemd_probe=lambda: False,
        gui_application_probe=lambda: False,
        user_id_reader=lambda: 501,
        command_runner=host.run,
        status_reader=host.read_status,
    )

    assert calls == [("tailscaled",) if no_sudo else ("sudo", "tailscaled")]
    assert host.commands == []
    assert process.terminated is False


@pytest.mark.parametrize("failure", ["exit", "timeout", "cancel"])
async def test_managerless_startup_failure_releases_only_its_starting_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    process = _DaemonProcess(returncode=42 if failure == "exit" else None)
    monkeypatch.setattr(access.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(access.tempfile, "tempdir", str(tmp_path))
    observation_entered = anyio.Event()
    reads = 0

    async def status() -> TailscaleAuthenticationObservation:
        nonlocal reads
        reads += 1
        if reads > 1 and failure == "cancel":
            observation_entered.set()
            await anyio.sleep_forever()
        return _UNREACHABLE

    async def start() -> None:
        await ensure_remote_access_daemon(
            no_sudo=True,
            command_probe=_only_tailscale_installed,
            systemd_probe=lambda: False,
            gui_application_probe=lambda: False,
            status_reader=status,
            ready_timeout_seconds=0,
        )

    if failure == "cancel":
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(start)
            await observation_entered.wait()
            tasks.cancel_scope.cancel()
    else:
        with pytest.raises(ValueError) as error:
            await start()
        logs = tuple(tmp_path.glob("perdura-tailscaled-*/tailscaled.log"))
        assert len(logs) == 1
        assert str(logs[0]) in str(error.value)
    assert process.reaped is True
    assert process.terminated is (failure != "exit")


async def test_managerless_exec_failure_closes_the_parent_log_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    descriptors: list[int] = []

    def missing(
        argv: tuple[str, ...],
        *,
        stdin: int,
        stdout: int,
        stderr: int,
        shell: bool,
        start_new_session: bool,
    ) -> _DaemonProcess:
        del argv, stdin, stderr, shell, start_new_session
        descriptors.append(stdout)
        raise FileNotFoundError("tailscaled executable is missing")

    monkeypatch.setattr(access.subprocess, "Popen", missing)
    monkeypatch.setattr(access.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(ValueError, match="tailscaled executable is missing") as error:
        await ensure_remote_access_daemon(
            no_sudo=True,
            command_probe=_only_tailscale_installed,
            systemd_probe=lambda: False,
            gui_application_probe=lambda: False,
            status_reader=_reader(_UNREACHABLE),
        )
    logs = tuple(tmp_path.glob("perdura-tailscaled-*/tailscaled.log"))
    assert len(logs) == 1
    assert str(logs[0]) in str(error.value)
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        os.fstat(descriptors[0])


async def test_an_absent_client_cannot_be_started() -> None:
    host = _Host()

    with pytest.raises(ValueError):
        await ensure_remote_access_daemon(
            command_probe=lambda _command: None,
            systemd_probe=lambda: False,
            gui_application_probe=lambda: False,
            user_id_reader=lambda: 501,
            command_runner=host.run,
            status_reader=host.read_status,
        )

    assert host.commands == []
