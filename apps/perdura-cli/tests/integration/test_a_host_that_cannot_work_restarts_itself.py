"""A supervised Host whose process broker dies starts again by itself.

`perdura start` runs the Host as its child. A Run is spinning in a Step when
the test kills that Host's process broker: the Host stops through its ordinary
shutdown, `perdura start` starts a new Host, and the existing restart recovery
settles the interrupted Step so the Run finishes on the new Host. Status then
says the Host restarted itself and why, and a SIGTERM to `perdura start` stops
it without another start.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import httpx
import psutil
import pytest
import yaml
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    QueuedInferenceServer,
    ScriptedModel,
    execute_python_turn,
    reserve_local_port,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.abi.context import ContextGoalStatus
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.host_restart import (
    HostRestartReason,
    host_restart_path,
    read_host_restart,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_READY_LINE = b"[api] resident ApplicationServices ready"
_BROKER_MODULE = "perdura.infra.process.broker_server"
_SPIN_MARKER = "spinning.marker"
_SPIN_TURN = execute_python_turn(
    "Spinning in this Step until the Host loses its process broker.",
    "from pathlib import Path\n"
    f"Path(me.agentdir).joinpath({_SPIN_MARKER!r}).write_text("
    '"spinning", encoding="utf-8")\n'
    "spins = 0\n"
    "while True:\n"
    "    spins += 1\n",
)
_FINISH_TURN = execute_python_turn("Finishing the goal.", "return True\n")


def _environment(instance_dir: Path, home: Path, temporary: Path) -> dict[str, str]:
    return host_subprocess_environment(
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(instance_dir),
        TMPDIR=str(temporary),
        OPENAI_API_KEY=SCRIPTED_PROVIDER_API_KEY,
    )


def _perdura(instance_dir: Path, *arguments: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "perdura",
        "--instance",
        str(instance_dir),
        *arguments,
    ]


async def _pump(stream: anyio.abc.ByteReceiveStream, received: bytearray) -> None:
    async for chunk in stream:
        received.extend(chunk)


async def _until_ready(
    supervisor: anyio.abc.Process, received: bytearray, times: int
) -> None:
    """Wait for the Host's ready line, or say why none can come any more."""

    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while received.count(_READY_LINE) < times and supervisor.returncode is None:
            await anyio.sleep(0.2)
    if received.count(_READY_LINE) < times:
        raise AssertionError(
            f"perdura start wrote {received.count(_READY_LINE)} of {times} ready "
            f"lines; its exit status is {supervisor.returncode}; its output ends with:\n"
            f"{received[-8000:].decode(errors='replace')}"
        )


async def _until_held_by_another(
    instance_dir: Path, previous: InstanceLockHolder
) -> InstanceLockHolder:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            holder = read_instance_lock_holder(instance_lock_path(instance_dir))
            if holder is not None and holder.pid != previous.pid:
                return holder
            await anyio.sleep(0.2)


def _broker_of(host: InstanceLockHolder) -> psutil.Process:
    brokers = [
        child
        for child in psutil.Process(host.pid).children()
        if _BROKER_MODULE in child.cmdline()
    ]
    assert len(brokers) == 1, brokers
    return brokers[0]


async def _get(port: int, instance_dir: Path, path: str, **params: object) -> object:
    token = InstanceApiToken(instance_dir).read()
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS), trust_env=False
    ) as client:
        response = await client.get(
            f"http://127.0.0.1:{port}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )
    assert response.status_code == 200, response.text
    return response.json()


async def _only_context_id(port: int, instance_dir: Path) -> str:
    listed = await _get(port, instance_dir, "/api/v1/workspaces")
    assert isinstance(listed, dict)
    (item,) = listed["items"]
    context_id = item["workspace_id"]
    assert isinstance(context_id, str)
    return context_id


async def _until_goal_settles(port: int, instance_dir: Path, context_id: str) -> str:
    unsettled = {ContextGoalStatus.PENDING.value}
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            result = await _get(
                port,
                instance_dir,
                f"/api/v1/contexts/{context_id}/result",
                wait_for_result=False,
            )
            assert isinstance(result, dict)
            status = result["status"]
            assert isinstance(status, str)
            if status not in unsettled:
                return status
            await anyio.sleep(0.5)


async def _dashboard_health(port: int, instance_dir: Path) -> dict[str, object]:
    """Sign in the way the Dashboard does and read its health report."""

    token = InstanceApiToken(instance_dir).read()
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        timeout=httpx.Timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        trust_env=False,
    ) as client:
        issued = await client.post(
            "/ui-api/v1/auth/sign-in-codes",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "code"},
        )
        assert issued.status_code == 200, issued.text
        session = await client.post(
            "/ui-api/v1/auth/session",
            json={"code": issued.json()["code"]},
            headers={"Idempotency-Key": "session"},
        )
        assert session.status_code == 204, session.text
        health = await client.get("/ui-api/v1/health")
    assert health.status_code == 200, health.text
    report = health.json()
    assert isinstance(report, dict)
    return report


async def _status(instance_dir: Path, environment: dict[str, str]) -> dict[str, object]:
    completed = await anyio.run_process(
        _perdura(instance_dir, "status", "--json"), env=environment, check=False
    )
    assert completed.returncode == 0, completed.stderr.decode()
    payload = json.loads(completed.stdout)
    assert isinstance(payload, dict)
    return payload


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


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Starts the prepared public perdura CLI (start, run, status) with fixed argv, a test-owned instance, HOME and port, and a scripted local model.",
)
@pytest.mark.anyio
async def test_a_host_that_loses_its_broker_restarts_and_finishes_the_run(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance_dir = tmp_path / "instance"
    instance_dir.mkdir()
    temporary = Path(tempfile.mkdtemp(prefix="h-restart-", dir=tempfile.gettempdir()))
    instance_config_path(instance_dir).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "runtime_operation_timeout_seconds": 60.0,
                        "decision_phase_timeout_seconds": 60.0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    environment = _environment(instance_dir, home, temporary)
    port = reserve_local_port()
    supervisor: anyio.abc.Process | None = None
    run: anyio.abc.Process | None = None
    with QueuedInferenceServer((_SPIN_TURN, _FINISH_TURN, _FINISH_TURN)) as inference:
        await write_scripted_models(instance_dir, inference.port, (ScriptedModel(),))
        supervisor = await anyio.open_process(
            _perdura(instance_dir, "start", "--no-open", "--port", str(port)),
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        received = bytearray()
        try:
            assert supervisor.stdout is not None
            async with anyio.create_task_group() as pumps:
                pumps.start_soon(_pump, supervisor.stdout, received)
                await _until_ready(supervisor, received, 1)
                first_host = read_instance_lock_holder(instance_lock_path(instance_dir))
                assert first_host is not None
                assert first_host.pid != supervisor.pid
                run = await anyio.open_process(
                    [
                        sys.executable,
                        "-m",
                        "perdura",
                        "run",
                        "spin until the broker is gone, then finish",
                        "--model",
                        SCRIPTED_MODEL_ID,
                        "--mcp-servers",
                        "[]",
                        "--connect",
                        f"http://127.0.0.1:{port}",
                    ],
                    env=environment,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not any(
                        instance_dir.glob(f"contexts/*/shared/{_SPIN_MARKER}")
                    ):
                        await anyio.sleep(0.2)
                context_id = await _only_context_id(port, instance_dir)

                _broker_of(first_host).kill()

                second_host = await _until_held_by_another(instance_dir, first_host)
                await _until_ready(supervisor, received, 2)
                assert supervisor.returncode is None
                # The record beside the Instance lock names the loss and the
                # Host the restart started.
                record = read_host_restart(instance_dir)
                assert record is not None
                assert record.reason is HostRestartReason.PROCESS_BROKER_LOST
                assert record.restarted_process is not None
                assert record.restarted_process.pid == second_host.pid

                status = await _status(instance_dir, environment)
                host = status["host"]
                assert isinstance(host, dict)
                assert host["holder"]["pid"] == second_host.pid
                assert (
                    host["restart"]["reason"] == HostRestartReason.PROCESS_BROKER_LOST
                )
                health = await _dashboard_health(port, instance_dir)
                items = health["items"]
                assert isinstance(items, list)
                (restart_item,) = [
                    item for item in items if item["id"] == "runtime.restart"
                ]
                assert restart_item["status"] == "ok"

                settled = await _until_goal_settles(port, instance_dir, context_id)
                assert settled == ContextGoalStatus.RETURNED.value

                os.kill(supervisor.pid, signal.SIGTERM)
                with anyio.fail_after(HOST_STOP_DEADLINE_SECONDS):
                    await supervisor.wait()
                pumps.cancel_scope.cancel()
            assert supervisor.returncode == 0, bytes(received[-4000:])
            assert received.count(_READY_LINE) == 2
            assert (
                InstanceLock.read_live_holder(instance_lock_path(instance_dir)) is None
            )
        finally:
            await _release(run)
            await _release(supervisor)


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Starts the prepared public perdura CLI (start, status) with fixed argv, a test-owned instance and HOME, and a port this test holds.",
)
@pytest.mark.anyio
async def test_a_host_that_keeps_failing_stops_restarting_and_says_why(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance_dir = tmp_path / "instance"
    temporary = Path(tempfile.mkdtemp(prefix="h-loop-", dir=tempfile.gettempdir()))
    environment = _environment(instance_dir, home, temporary)
    port = reserve_local_port()
    received = bytearray()
    looping = await anyio.open_process(
        _perdura(instance_dir, "start", "--no-open", "--port", str(port)),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        assert looping.stdout is not None
        async with anyio.create_task_group() as pumps:
            pumps.start_soon(_pump, looping.stdout, received)
            # Each Host is killed once it is ready, as an out-of-memory kill
            # would: the first start and five quick restarts.
            for started in range(1, 7):
                await _until_ready(looping, received, started)
                host = InstanceLock.read_live_holder(instance_lock_path(instance_dir))
                assert host is not None
                os.kill(host.pid, signal.SIGKILL)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await looping.wait()
            pumps.cancel_scope.cancel()
    finally:
        await _release(looping)
    assert looping.returncode != 0
    assert received.count(_READY_LINE) == 6

    stopped = await _status(instance_dir, environment)
    host = stopped["host"]
    assert isinstance(host, dict)
    assert host["health"] == "not_running"
    restart = host["restart"]
    assert restart["reason"] == HostRestartReason.HOST_ENDED
    assert restart["exit_status"] == -signal.SIGKILL
    assert restart["restarts"] == 5
    assert restart["stopped_restarting_at"] is not None

    # The next start states the stop through the Host it starts.
    port = reserve_local_port()
    received.clear()
    supervisor = await anyio.open_process(
        _perdura(instance_dir, "start", "--no-open", "--port", str(port)),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        assert supervisor.stdout is not None
        async with anyio.create_task_group() as pumps:
            pumps.start_soon(_pump, supervisor.stdout, received)
            await _until_ready(supervisor, received, 1)
            running = await _status(instance_dir, environment)
            host = running["host"]
            assert isinstance(host, dict)
            assert host["health"] == "running"
            assert host["restart"] == restart
            health = await _dashboard_health(port, instance_dir)
            items = health["items"]
            assert isinstance(items, list)
            assert [item["id"] for item in items].count("runtime.restart") == 1
            os.kill(supervisor.pid, signal.SIGTERM)
            with anyio.fail_after(HOST_STOP_DEADLINE_SECONDS):
                await supervisor.wait()
            pumps.cancel_scope.cancel()
        assert supervisor.returncode == 0, bytes(received[-4000:])
    finally:
        await _release(supervisor)

    after = await _status(instance_dir, environment)
    host = after["host"]
    assert isinstance(host, dict)
    assert host["restart"] is None


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Starts the prepared public perdura CLI (start, status) with fixed argv, a test-owned instance and HOME, and a port this test holds.",
)
@pytest.mark.anyio
async def test_a_host_that_cannot_start_fails_at_once_without_a_restart(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance_dir = tmp_path / "instance"
    temporary = Path(tempfile.mkdtemp(prefix="h-held-", dir=tempfile.gettempdir()))
    environment = _environment(instance_dir, home, temporary)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        # Another program holds the port, so the Host fails before it is ready.
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = held.getsockname()[1]
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            refused = await anyio.run_process(
                _perdura(instance_dir, "start", "--no-open", "--port", str(port)),
                env=environment,
                check=False,
            )

    assert refused.returncode != 0
    assert str(port) in refused.stderr.decode()
    assert not host_restart_path(instance_dir).exists()
    status = await _status(instance_dir, environment)
    host = status["host"]
    assert isinstance(host, dict)
    assert host["restart"] is None
