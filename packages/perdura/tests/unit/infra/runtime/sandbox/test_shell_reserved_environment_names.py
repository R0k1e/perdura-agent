"""Behavior: a Shell session refuses caller data that names runtime authority.

The runtime writes the Task's identity, the sandbox handshake and the network
gateway route itself. A caller that supplies one of those names is neither
obeyed nor quietly ignored: the session fails before a process is spawned, so
the Agent learns that the value it thought it set never applied. The same
boundary lets the seven TLS trust names through untouched, because trust is
process input rather than Perdura control.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from perdura.abi.execution.process_environment import (
    OUTBOUND_TLS_DIRECTORY_ENV_NAME,
    OUTBOUND_TLS_FILE_ENV_NAMES,
    EnvironmentBoundaryError,
    HostExecutionPolicy,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.sandbox.shell import PersistentShell

_bash_required = pytest.mark.skipif(
    shutil.which("bash") is None,
    reason="a real shell session needs bash",
)

_RUNTIME_OWNED_NAMES = (
    "PERDURA_ZMQ_CMD_ADDR",
    "PERDURA_ZMQ_EVT_ADDR",
    "PERDURA_PATCH_CONFIG_PATH",
    "PERDURA_RUNTIME_IDENTITY",
    "PERDURA_BOOT_REQUESTED_AT_NS",
    "PERDURA_EGRESS_TOKEN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def _session(
    workdir: Path,
    *,
    task_dotenv: CapturedTaskDotenv,
    snapshot=None,
    registry: ProcessRegistry | None = None,
) -> PersistentShell:
    session = PersistentShell(
        host_environment=snapshot or real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        task_dotenv=task_dotenv,
        bwrap_cmd=None,
        registry=registry,
    )
    session.start(str(workdir))
    return session


@pytest.mark.parametrize("name", _RUNTIME_OWNED_NAMES)
def test_a_job_dotenv_may_not_take_a_runtime_owned_name(
    name: str,
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    (shared / ".env").write_text(f"{name}=caller-supplied\n", encoding="utf-8")

    with pytest.raises(EnvironmentBoundaryError) as failure:
        _session(
            workdir,
            task_dotenv=CapturedTaskDotenv(
                job_text=(shared / ".env").read_text(encoding="utf-8"),
                task_text=None,
            ),
        ).get_env()

    assert name in str(failure.value)
    assert "job .env" in str(failure.value)


@pytest.mark.parametrize("name", _RUNTIME_OWNED_NAMES)
def test_a_task_dotenv_may_not_take_a_runtime_owned_name(
    name: str,
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    (workdir / ".env").write_text(f"{name}=caller-supplied\n", encoding="utf-8")

    with pytest.raises(EnvironmentBoundaryError) as failure:
        _session(
            workdir,
            task_dotenv=CapturedTaskDotenv(
                job_text=None,
                task_text=(workdir / ".env").read_text(encoding="utf-8"),
            ),
        ).get_env()

    assert name in str(failure.value)
    assert "task .env" in str(failure.value)


@pytest.mark.anyio
@_bash_required
@pytest.mark.parametrize("name", _RUNTIME_OWNED_NAMES)
async def test_an_invocation_may_not_take_a_runtime_owned_name(
    name: str,
    tmp_path: Path,
) -> None:
    """The refusal happens before the command runs, not after it observed one."""

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    session = _session(
        workdir, task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None)
    )
    try:
        with pytest.raises(EnvironmentBoundaryError) as failure:
            await session.spawn_with_env(
                ("bash", "-c", "printf ran"),
                timeout=10,
                env={name: "caller-supplied"},
            )
    finally:
        await session.stop()

    assert name in str(failure.value)


@pytest.mark.anyio
@_bash_required
async def test_a_host_only_control_name_is_refused_from_an_invocation(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    session = _session(
        workdir, task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None)
    )
    try:
        with pytest.raises(EnvironmentBoundaryError) as failure:
            await session.spawn_with_env(
                ("bash", "-c", "printf ran"),
                timeout=10,
                env={"PERDURA_INSTANCE_DIR": "/somewhere/else"},
            )
    finally:
        await session.stop()

    assert "PERDURA_INSTANCE_DIR" in str(failure.value)


def test_a_host_only_control_name_never_reaches_a_session(tmp_path: Path) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    snapshot = capture_host_execution_snapshot(
        {
            "PATH": os.environ.get("PATH", "/usr/bin"),
            "PERDURA_INSTANCE_DIR": "/host/instance",
            "PERDURA_DASHBOARD_URL": "http://127.0.0.1:8000",
            "PERDURA_DASHBOARD_PORT": "8000",
            "PERDURA_DASHBOARD_ACCESS_SCOPE": "local",
            "PERDURA_DASHBOARD_REMOTE_HOST": "serve.example",
            "PERDURA_LOOP_WATCHDOG_STALL_SECONDS": "5",
            "PERDURA_LOG_LEVEL": "not-a-level",
        }
    )

    environment = _session(
        workdir,
        snapshot=snapshot,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    ).get_env()

    for name in (
        "PERDURA_INSTANCE_DIR",
        "PERDURA_DASHBOARD_URL",
        "PERDURA_DASHBOARD_PORT",
        "PERDURA_DASHBOARD_ACCESS_SCOPE",
        "PERDURA_DASHBOARD_REMOTE_HOST",
        "PERDURA_LOOP_WATCHDOG_STALL_SECONDS",
        "PERDURA_LOG_LEVEL",
    ):
        assert name not in environment


@pytest.mark.asyncio
@_bash_required
async def test_a_child_private_ca_reaches_the_child_and_not_this_process(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The CLI's own trust anchors travel with it; the Host's never change."""

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    certificate = tmp_path / "private_cli_ca.pem"
    certificate.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    directory = tmp_path / "private_cli_ca_directory"
    directory.mkdir()
    trust = {
        **{name: str(certificate) for name in OUTBOUND_TLS_FILE_ENV_NAMES},
        OUTBOUND_TLS_DIRECTORY_ENV_NAME: str(directory),
    }
    host_before = dict(os.environ)

    session = _session(
        workdir,
        registry=process_registry,
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
    )
    try:
        invocation = await session.spawn_with_env(
            (
                "bash",
                "-c",
                'printf "%s|%s" "$SSL_CERT_FILE" "$SSL_CERT_DIR"',
            ),
            timeout=10,
            env=trust,
        )
        completed = await invocation.result()
        stdout, exit_code = completed.stdout, completed.exit_code
    finally:
        await session.stop()

    assert exit_code == 0
    assert stdout == f"{certificate}|{directory}"
    assert dict(os.environ) == host_before
    for name in trust:
        assert os.environ.get(name) != str(certificate)
