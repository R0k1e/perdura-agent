"""A real `perdura start` SIGTERM keeps an interrupted goal unfinished.

Held inference and a sandbox that is still in synchronous CPU code are stopped
through the CLI process, not through an in-process signal mock. The goal is
read back from a later Host on the same temporary Instance. The Host's merged
output is kept through EOF, including the interpreter tracker tail.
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
import yaml
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    QueuedInferenceServer,
    ScriptedModel,
    StalledInferenceServer,
    execute_python_turn,
    reserve_local_port,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.abi.context import ContextGoalStatus
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS

pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_HOST_READY_LINE = "[api] resident ApplicationServices ready"
_HOST_STOP_LIMIT_SECONDS = HOST_STOP_DEADLINE_SECONDS
_BUSY_MARKER_NAME = "busy-spin.marker"
_BUSY_TURN = execute_python_turn(
    "Spinning in this Step until the Host stops.",
    "from pathlib import Path\n"
    f"Path(me.agentdir).joinpath({_BUSY_MARKER_NAME!r}).write_text("
    '"spinning", encoding="utf-8")\n'
    "spins = 0\n"
    "while True:\n"
    "    spins += 1\n",
)
_COMPLETED = {ContextGoalStatus.RETURNED.value, ContextGoalStatus.RETURNED.value}


def _environment(instance_dir: Path, home: Path, temporary: Path) -> dict[str, str]:
    return host_subprocess_environment(
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(instance_dir),
        TMPDIR=str(temporary),
        OPENAI_API_KEY=SCRIPTED_PROVIDER_API_KEY,
    )


async def _pump(
    stream: anyio.abc.ByteReceiveStream,
    received: bytearray,
    ready: anyio.Event | None = None,
    finished: anyio.Event | None = None,
) -> None:
    try:
        async for chunk in stream:
            received.extend(chunk)
            if ready is not None and _HOST_READY_LINE.encode() in received:
                ready.set()
    finally:
        if ready is not None:
            ready.set()
        if finished is not None:
            finished.set()


async def _await_captured(*finished: anyio.Event) -> None:
    """Read owned pipes through EOF without extending the stop bound."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        for event in finished:
            await event.wait()


def _assert_host_process_cleaned(host: anyio.abc.Process, received: bytearray) -> None:
    assert host.returncode == 0, bytes(received[-4000:])
    assert b"leaked semaphore" not in bytes(received).lower(), bytes(received[-4000:])


async def _wait_until_ready(received: bytearray, ready: anyio.Event) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await ready.wait()
    if _HOST_READY_LINE.encode() not in received:
        raise AssertionError(
            "perdura start ended before it was ready; "
            f"output_tail={bytes(received[-4000:])!r}"
        )


async def _open_host(
    instance_dir: Path,
    home: Path,
    temporary: Path,
    port: int,
) -> anyio.abc.Process:
    return await anyio.open_process(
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
        env=_environment(instance_dir, home, temporary),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


async def _open_run(
    instance_dir: Path,
    home: Path,
    temporary: Path,
    port: int,
    goal: str,
) -> anyio.abc.Process:
    return await anyio.open_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "run",
            goal,
            "--model",
            SCRIPTED_MODEL_ID,
            "--mcp-servers",
            "[]",
            "--connect",
            f"http://127.0.0.1:{port}",
        ],
        env=_environment(instance_dir, home, temporary),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


async def _stop_owned(process: anyio.abc.Process, *, limit: float) -> None:
    """SIGTERM the CLI leader with a backstop for a stuck process."""
    os.kill(process.pid, signal.SIGTERM)
    with anyio.move_on_after(limit) as scope:
        await process.wait()
    if scope.cancel_called:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await process.wait()


async def _release(process: anyio.abc.Process | None) -> None:
    if process is None:
        return
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            process.kill()
        with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await process.wait()
    await process.aclose()


async def _authorized_get(
    port: int, instance_dir: Path, path: str, **params: object
) -> httpx.Response:
    token = InstanceApiToken(instance_dir).read()
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    ) as client:
        return await client.get(
            f"http://127.0.0.1:{port}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )


async def _workspace_id(port: int, instance_dir: Path) -> str:
    response = await _authorized_get(port, instance_dir, "/api/v1/workspaces")
    assert response.status_code == 200, response.status_code
    items = response.json()["items"]
    assert len(items) == 1, [item.get("goal") for item in items]
    workspace_id = items[0]["workspace_id"]
    assert isinstance(workspace_id, str) and workspace_id
    return workspace_id


async def _goal_status(
    instance_dir: Path, home: Path, temporary: Path, context_id: str
) -> str:
    port = reserve_local_port()
    host = await _open_host(instance_dir, home, temporary, port)
    received = bytearray()
    try:
        assert host.stdout is not None
        ready = anyio.Event()
        async with anyio.create_task_group() as pumps:
            pumps.start_soon(_pump, host.stdout, received, ready)
            await _wait_until_ready(received, ready)
            response = await _authorized_get(
                port,
                instance_dir,
                f"/api/v1/contexts/{context_id}/result",
                wait_for_result=False,
            )
            assert response.status_code == 200, response.status_code
            status = response.json()["status"]
            assert isinstance(status, str)
            pumps.cancel_scope.cancel()
        return status
    finally:
        if host.returncode is None:
            await _stop_owned(host, limit=_HOST_STOP_LIMIT_SECONDS)
        await host.aclose()


def _assert_uncompleted(status: str) -> None:
    assert status not in _COMPLETED, (
        f"Host stop recorded a completed goal; status={status!r}"
    )


async def _wait_for_marker(instance_dir: Path) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not any(instance_dir.glob(f"contexts/*/shared/{_BUSY_MARKER_NAME}")):
            await anyio.sleep(0.2)


@pytest.mark.anyio
async def test_host_sigterm_during_held_inference_leaves_the_goal_uncompleted(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance_dir = tmp_path / "instance"
    temporary = Path(tempfile.mkdtemp(prefix="h-held-", dir=tempfile.gettempdir()))
    port = reserve_local_port()
    host: anyio.abc.Process | None = None
    run: anyio.abc.Process | None = None
    with StalledInferenceServer() as inference:
        await write_scripted_models(instance_dir, inference.port, (ScriptedModel(),))
        host = await _open_host(instance_dir, home, temporary, port)
        received = bytearray()
        try:
            assert host.stdout is not None
            ready = anyio.Event()
            host_done = anyio.Event()
            run_out_done = anyio.Event()
            run_err_done = anyio.Event()
            async with anyio.create_task_group() as pumps:
                pumps.start_soon(_pump, host.stdout, received, ready, host_done)
                await _wait_until_ready(received, ready)
                run = await _open_run(
                    instance_dir,
                    home,
                    temporary,
                    port,
                    "hold the provider request until the Host stops",
                )
                assert run.stdout is not None and run.stderr is not None
                pumps.start_soon(_pump, run.stdout, bytearray(), None, run_out_done)
                pumps.start_soon(_pump, run.stderr, bytearray(), None, run_err_done)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await anyio.to_thread.run_sync(
                        inference.request_started.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                assert inference.request_count >= 1
                context_id = await _workspace_id(port, instance_dir)
                await _stop_owned(host, limit=_HOST_STOP_LIMIT_SECONDS)
                await _await_captured(host_done)
                _assert_host_process_cleaned(host, received)
                with anyio.move_on_after(_HOST_STOP_LIMIT_SECONDS):
                    await run.wait()
                if run.returncode is None:
                    try:
                        os.killpg(run.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        run.kill()
                    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await run.wait()
                await _await_captured(run_out_done, run_err_done)
            status = await _goal_status(instance_dir, home, temporary, context_id)
            _assert_uncompleted(status)
            # The stop ended the model request; it is not the goal's failure.
            # The next start recovers the interrupted Step and keeps working.
            assert status == ContextGoalStatus.PENDING.value
        finally:
            await _release(run)
            await _release(host)


@pytest.mark.anyio
async def test_host_sigterm_during_busy_cpu_leaves_the_goal_uncompleted(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance_dir = tmp_path / "instance"
    temporary = Path(tempfile.mkdtemp(prefix="h-busy-", dir=tempfile.gettempdir()))
    port = reserve_local_port()
    host: anyio.abc.Process | None = None
    run: anyio.abc.Process | None = None
    # SIGTERM still arrives after the busy marker. Synchronous code stops at
    # its configured compute deadline, so this case need not wait 60 seconds.
    instance_dir.mkdir()
    instance_config_path(instance_dir).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "runtime_operation_timeout_seconds": 8.0,
                        "decision_phase_timeout_seconds": 60.0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with QueuedInferenceServer((_BUSY_TURN,)) as inference:
        inference.hold_first_response()
        await write_scripted_models(instance_dir, inference.port, (ScriptedModel(),))
        host = await _open_host(instance_dir, home, temporary, port)
        received = bytearray()
        try:
            assert host.stdout is not None
            ready = anyio.Event()
            host_done = anyio.Event()
            run_out_done = anyio.Event()
            run_err_done = anyio.Event()
            async with anyio.create_task_group() as pumps:
                pumps.start_soon(_pump, host.stdout, received, ready, host_done)
                await _wait_until_ready(received, ready)
                run = await _open_run(
                    instance_dir,
                    home,
                    temporary,
                    port,
                    "stay in synchronous CPU code until the Host stops",
                )
                assert run.stdout is not None and run.stderr is not None
                pumps.start_soon(_pump, run.stdout, bytearray(), None, run_out_done)
                pumps.start_soon(_pump, run.stderr, bytearray(), None, run_err_done)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    requested = await anyio.to_thread.run_sync(
                        inference.first_response_requested.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                assert requested
                context_id = await _workspace_id(port, instance_dir)
                inference.release_first_response()
                await _wait_for_marker(instance_dir)
                await _stop_owned(host, limit=_HOST_STOP_LIMIT_SECONDS)
                await _await_captured(host_done)
                _assert_host_process_cleaned(host, received)
                with anyio.move_on_after(_HOST_STOP_LIMIT_SECONDS):
                    await run.wait()
                if run.returncode is None:
                    try:
                        os.killpg(run.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        run.kill()
                    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await run.wait()
                await _await_captured(run_out_done, run_err_done)
        finally:
            await _release(run)
            await _release(host)
    status = await _goal_status(instance_dir, home, temporary, context_id)
    _assert_uncompleted(status)
