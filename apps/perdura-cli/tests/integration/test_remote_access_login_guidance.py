from __future__ import annotations

import json
import os
import socket
import stat
import sys
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


def _subprocess_environment(bin_dir: Path) -> dict[str, str]:
    """The stub `tailscale` and `sudo` in `bin_dir` must win over any real ones."""

    forwarded = subprocess_environment()
    return subprocess_environment(
        PATH=f"{bin_dir}{os.pathsep}{forwarded['PATH']}",
        PERDURA_INSTANCE_DIR=str(bin_dir.parent / "instance"),
    )


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


async def test_remote_access_login_guides_authorization_through_public_cli(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # A daemon that answers and reports an authenticated device, so the command
    # can be observed reporting the state it actually reached.
    _write_executable(
        bin_dir / "tailscale",
        "#!/bin/sh\n"
        'if [ "$1" = "status" ]; then\n'
        '  printf \'%s\' \'{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [ "${PERDURA_TEST_SUDO:-0}" != "1" ]; then exit 42; fi\n'
        "printf '%s\\n' 'To authenticate, visit https://login.tailscale.com/a/abc'\n",
    )
    _write_executable(
        bin_dir / "sudo",
        '#!/bin/sh\nexport PERDURA_TEST_SUDO=1\nexec tailscale "$@"\n',
    )

    completed = await anyio.run_process(
        [sys.executable, "-m", "perdura", "remote-access", "login"],
        env=_subprocess_environment(bin_dir),
        check=False,
    )

    stdout = completed.stdout.decode("utf-8")
    completed.stderr.decode("utf-8")
    assert completed.returncode == 0
    assert "https://login.tailscale.com/a/abc" in stdout


async def test_remote_status_reports_prerequisites_on_an_instance_without_a_host(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "tailscale",
        "#!/bin/sh\n"
        'printf \'%s\' \'{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}\'\n',
    )
    completed = await anyio.run_process(
        [sys.executable, "-m", "perdura", "remote-access", "status"],
        env=_subprocess_environment(bin_dir),
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode()
    assert completed.stdout.decode().startswith("Remote access prerequisites ready:")


@pytest.mark.parametrize("command", ["daemon", "setup"])
async def test_remote_missing_client_reuses_the_status_prerequisite_guide(
    tmp_path: Path,
    command: str,
) -> None:
    bin_dir = tmp_path / "empty-bin"
    bin_dir.mkdir()
    env = subprocess_environment(
        PATH=str(bin_dir),
        PERDURA_INSTANCE_DIR=str(tmp_path / "instance"),
    )
    status = await anyio.run_process(
        [sys.executable, "-m", "perdura", "remote-access", "status"],
        env=env,
        check=False,
    )
    failed = await anyio.run_process(
        [sys.executable, "-m", "perdura", "remote-access", command],
        env=env,
        check=False,
    )
    guide = "perdura remote-access setup"
    assert status.returncode == 1
    assert guide in status.stdout.decode()
    assert failed.returncode == 1
    assert guide in failed.stderr.decode()


async def test_remote_access_login_no_sudo_uses_the_non_privileged_process(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "tailscale",
        "#!/bin/sh\nprintf '%s\\n' 'To authenticate, visit https://login.tailscale.com/a/no-sudo'\n",
    )
    _write_executable(bin_dir / "sudo", "#!/bin/sh\nexit 99\n")

    completed = await anyio.run_process(
        [sys.executable, "-m", "perdura", "remote-access", "login", "--no-sudo"],
        env=_subprocess_environment(bin_dir),
        check=False,
    )

    stdout = completed.stdout.decode("utf-8")
    assert completed.returncode == 0
    assert "https://login.tailscale.com/a/no-sudo" in stdout


async def test_remote_access_login_reports_tailscale_failure_without_success(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "tailscale",
        "#!/bin/sh\nprintf '%s\\n' 'Access denied: checkprefs access denied'\nexit 1\n",
    )
    _write_executable(bin_dir / "sudo", '#!/bin/sh\nexec tailscale "$@"\n')

    completed = await anyio.run_process(
        [sys.executable, "-m", "perdura", "remote-access", "login"],
        env=_subprocess_environment(bin_dir),
        check=False,
    )

    stdout = completed.stdout.decode("utf-8")
    stderr = completed.stderr.decode("utf-8")
    combined = f"{stdout}\n{stderr}"
    assert completed.returncode != 0
    assert "checkprefs access denied" in combined


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The generated driver selects only fixture-provided tailscale executables and a fake sudo proxy; it observes daemon/log lifecycle without acquiring system packages.",
)
@pytest.mark.parametrize("no_sudo", [False, True])
async def test_managerless_daemon_keeps_a_private_log_after_installer_exit(
    tmp_path: Path, no_sudo: bool
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scratch = tmp_path / ("shared temp" if no_sudo else "shared")
    scratch.mkdir()
    victim = tmp_path / "unrelated.log"
    victim.write_text("unrelated owner data", encoding="utf-8")
    (scratch / "perdura-tailscaled.log").symlink_to(victim)
    ready = tmp_path / "daemon-ready"
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(10)
    daemon = bin_dir / "tailscaled"
    _write_executable(
        daemon,
        f"#!{sys.executable}\n"
        "import json, os, pathlib, socket, stat\n"
        f"connection = socket.create_connection({listener.getsockname()!r})\n"
        "print('daemon started', flush=True)\n"
        "connection.sendall(json.dumps({'mode': stat.S_IMODE(os.fstat(1).st_mode), "
        "'session': os.getsid(0), 'pid': os.getpid()}).encode() + b'\\n')\n"
        f"pathlib.Path({str(ready)!r}).touch()\n"
        "connection.recv(1)\n"
        "print('daemon stopped', flush=True)\n"
        "connection.close()\n",
    )
    _write_executable(
        bin_dir / "tailscale",
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"ready = pathlib.Path({str(ready)!r}).exists()\n"
        'print(\'{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}\' '
        "if ready else 'failed to connect to local Tailscale service; is Tailscale running?', "
        "file=sys.stdout if ready else sys.stderr)\n"
        "sys.exit(0 if ready else 1)\n",
    )
    _write_executable(
        bin_dir / "sudo",
        f"#!{sys.executable}\nimport os, sys\nos.execvp(sys.argv[1], sys.argv[1:])\n",
    )
    driver = tmp_path / "installer.py"
    driver.write_text(
        "import anyio\n"
        "from perdura.infra.transport.remote_access.access import ensure_remote_access_daemon\n"
        "async def install():\n"
        f"    await ensure_remote_access_daemon(no_sudo={no_sudo!r}, "
        f"command_probe=lambda name: {str(bin_dir)!r} + '/' + name if name in ('tailscale', 'tailscaled') else None, "
        "systemd_probe=lambda: False, gui_application_probe=lambda: False)\n"
        "anyio.run(install)\n",
        encoding="utf-8",
    )
    connection: socket.socket | None = None
    try:
        completed = await anyio.run_process(
            [sys.executable, str(driver)],
            env={**_subprocess_environment(bin_dir), "TMPDIR": str(scratch)},
            check=False,
        )
        assert completed.returncode == 0, completed.stderr.decode()
        connection, _address = await anyio.to_thread.run_sync(listener.accept)
        connection.settimeout(10)
        with connection.makefile("rb") as report_stream:
            report = json.loads(report_stream.readline())
        assert victim.read_text(encoding="utf-8") == "unrelated owner data"
        logs = tuple(scratch.glob("perdura-tailscaled-*/tailscaled.log"))
        assert len(logs) == 1
        log = logs[0]
        assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert report["mode"] == 0o600
        assert report["session"] == report["pid"]
        assert log.read_text(encoding="utf-8") == "daemon started\n"
    finally:
        if connection is None and ready.exists():
            connection, _address = await anyio.to_thread.run_sync(listener.accept)
        if connection is not None:
            connection.sendall(b"x")
            await anyio.to_thread.run_sync(connection.recv, 4096)
            connection.close()
        listener.close()


pytestmark = pytest.mark.contract_family("cli.public")
