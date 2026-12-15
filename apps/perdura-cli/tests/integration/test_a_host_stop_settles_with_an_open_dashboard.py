"""A Host stop settles, without an ERROR record, while a Dashboard stream is open.

The public stop path is `perdura start` on a temporary Instance. An open
Dashboard SSE connection used to spend the full shutdown deadline draining
HTTP before lifespan teardown stopped work or released the Instance lock.
Merged stdout and stderr stay open through EOF so the interpreter tracker
tail is part of the observation. The stop itself stays inside its bound.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.queued_inference import reserve_local_port
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.primitive.logging import HOST_LOG_RELATIVE_PATH

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_HOST_READY_LINE = "[api] resident ApplicationServices ready"
_SHUTDOWN_COMPLETE = "[api] shutdown complete"
_RESOURCES_RELEASED = "[api] host resources released"
# The level field of a Host log record; a stop that settled writes no ERROR.
_ERROR_LEVEL_FIELD = "| ERROR    |"
_STREAM_PATH = "/ui-api/v1/projections/events"


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Starts and stops the prepared Perdura CLI with fixed arguments and test-owned Instances and port.",
)
@pytest.mark.parametrize("stop_with_cli", [False, True], ids=["signal", "cli"])
async def test_host_stop_releases_the_instance_lock_with_live_sse(
    tmp_path: Path,
    stop_with_cli: bool,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance_dir = tmp_path / "instance"
    port = reserve_local_port()
    lock_path = instance_lock_path(instance_dir)
    temporary = Path(tempfile.mkdtemp(prefix="hst", dir=tempfile.gettempdir()))
    environment = host_subprocess_environment(
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(instance_dir),
        TMPDIR=str(temporary),
    )
    process = await anyio.open_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "--instance",
            str(instance_dir),
            "start",
            "--no-open",
            "--port",
            str(port),
        ],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    received = bytearray()
    ready = anyio.Event()
    captured = anyio.Event()
    try:
        assert process.stdout is not None

        async def _capture_merged_output() -> None:
            assert process.stdout is not None
            try:
                async for chunk in process.stdout:
                    received.extend(chunk)
                    if _HOST_READY_LINE.encode() in received:
                        ready.set()
            finally:
                ready.set()
                captured.set()

        async with anyio.create_task_group() as pumps:
            pumps.start_soon(_capture_merged_output)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await ready.wait()
            if _HOST_READY_LINE.encode() not in received:
                raise AssertionError(
                    "perdura start ended before it was ready; "
                    f"output_tail={bytes(received[-4000:])!r}"
                )
            token = InstanceApiToken(instance_dir).read()
            assert InstanceLock.read_live_holder(lock_path) is not None
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            ) as client:
                async with client.stream(
                    "GET",
                    f"http://127.0.0.1:{port}{_STREAM_PATH}",
                    headers={"Authorization": f"Bearer {token}"},
                ) as response:
                    assert response.status_code == 200

                    async def _hold_stream() -> None:
                        try:
                            async for _chunk in response.aiter_bytes():
                                pass
                        except (httpx.HTTPError, anyio.ClosedResourceError):
                            return

                    async with anyio.create_task_group() as task_group:
                        task_group.start_soon(_hold_stream)
                        with anyio.move_on_after(
                            HOST_STOP_DEADLINE_SECONDS
                        ) as cancel_scope:
                            if stop_with_cli:
                                command = [
                                    sys.executable,
                                    "-m",
                                    "perdura",
                                    "--instance",
                                    str(instance_dir),
                                    "stop",
                                ]
                                other = await anyio.run_process(
                                    [
                                        *command[:4],
                                        str(tmp_path / "instance.supervisor"),
                                        "stop",
                                    ],
                                    env=environment,
                                    check=False,
                                )
                                assert other.returncode == 0, other.stderr
                                assert process.returncode is None
                                stopped = await anyio.run_process(
                                    command, env=environment, check=False
                                )
                                assert stopped.returncode == 0, stopped.stderr
                                assert b"Perdura is stopped." in stopped.stdout
                            else:
                                os.kill(process.pid, signal.SIGTERM)
                            await process.wait()
                        task_group.cancel_scope.cancel()
            assert not cancel_scope.cancel_called, (
                "the Host did not settle while a Dashboard stream "
                f"was open; output_tail={bytes(received[-4000:])!r}"
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await captured.wait()
            assert process.returncode == 0, bytes(received[-4000:])
            assert b"leaked semaphore" not in bytes(received).lower(), bytes(
                received[-4000:]
            )
            assert InstanceLock.read_live_holder(lock_path) is None
            if stop_with_cli:
                repeated = await anyio.run_process(
                    command, env=environment, check=False
                )
                assert repeated.returncode == 0, repeated.stderr
        host_log = (instance_dir / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
        assert _SHUTDOWN_COMPLETE in host_log, host_log[-4000:]
        assert _RESOURCES_RELEASED in host_log, host_log[-4000:]
        error_records = [
            line for line in host_log.splitlines() if _ERROR_LEVEL_FIELD in line
        ]
        assert error_records == [], host_log[-4000:]
    finally:
        if process.returncode is None:
            process.kill()
            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await process.wait()
        await process.aclose()
