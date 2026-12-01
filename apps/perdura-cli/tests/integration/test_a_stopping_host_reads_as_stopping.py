"""A Host SIGTERM classifies an in-flight connected run wait as unavailable.

The public path is `perdura start` plus `perdura run --connect` on a temporary
Instance. A Host stop used to force-cancel the completion long-poll into an
untyped HTTP 500, which the SDK reported as protocol.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    reserve_local_port,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.primitive.logging import HOST_LOG_RELATIVE_PATH

pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_HOST_READY_LINE = "[api] resident ApplicationServices ready"
_SHUTDOWN_COMPLETE = "[api] shutdown complete"
_PARK_TURN = execute_python_turn(
    "Parking until the Host stops.",
    "await suspend()",
)


def _json_object_from_stderr(stderr: bytes) -> dict[str, object]:
    payloads = [
        json.loads(line)
        for line in stderr.decode("utf-8", errors="replace").splitlines()
        if line.startswith("{")
    ]
    assert payloads, f"CLI printed no JSON failure; stderr_tail={stderr[-4000]!r}"
    payload = payloads[-1]
    assert isinstance(payload, dict)
    return payload


@pytest.mark.anyio
async def test_host_sigterm_classifies_an_in_flight_connect_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance_dir = tmp_path / "instance"
    port = reserve_local_port()
    temporary = Path(tempfile.mkdtemp(prefix="host-stop-", dir=tempfile.gettempdir()))
    with QueuedInferenceServer((_PARK_TURN,)) as inference:
        await configure_local_provider(instance_dir, inference.port, monkeypatch)
        env = host_subprocess_environment(
            HOME=str(home),
            PERDURA_INSTANCE_DIR=str(instance_dir),
            TMPDIR=str(temporary),
            OPENAI_API_KEY=SCRIPTED_PROVIDER_API_KEY,
        )
        host = await anyio.open_process(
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
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        run = None
        host_output = bytearray()
        try:
            assert host.stdout is not None

            host_ready = anyio.Event()

            async def _collect_host_output() -> None:
                assert host.stdout is not None
                async for chunk in host.stdout:
                    host_output.extend(chunk)
                    if _HOST_READY_LINE.encode() in host_output:
                        host_ready.set()

            async with anyio.create_task_group() as host_io:
                host_io.start_soon(_collect_host_output)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await host_ready.wait()
                run = await anyio.open_process(
                    [
                        sys.executable,
                        "-m",
                        "perdura",
                        "run",
                        "hold until the Host stops",
                        "--model",
                        SCRIPTED_MODEL_ID,
                        "--mcp-servers",
                        "[]",
                        "--connect",
                        f"http://127.0.0.1:{port}",
                    ],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                run_stderr = bytearray()

                async def _collect_run_stderr() -> None:
                    assert run is not None
                    assert run.stderr is not None
                    async for chunk in run.stderr:
                        run_stderr.extend(chunk)

                async with anyio.create_task_group() as run_io:
                    run_io.start_soon(_collect_run_stderr)
                    await inference.await_script_consumed()
                    assert run.returncode is None
                    os.kill(host.pid, signal.SIGTERM)
                    with anyio.move_on_after(HOST_STOP_DEADLINE_SECONDS) as host_scope:
                        await host.wait()
                    assert not host_scope.cancel_called, (
                        "the Host did not settle after SIGTERM during an "
                        "in-flight connect wait; "
                        f"output_tail={bytes(host_output[-4000:])!r}"
                    )
                    with anyio.move_on_after(
                        RUNTIME_OBSERVATION_BUDGET_SECONDS
                    ) as run_scope:
                        await run.wait()
                    assert not run_scope.cancel_called, (
                        "perdura run --connect did not end after the Host "
                        "stopped; "
                        f"returncode={run.returncode!r} "
                        f"stderr_tail={bytes(run_stderr[-4000:])!r}"
                    )
                    run_io.cancel_scope.cancel()
                host_io.cancel_scope.cancel()
            assert run.returncode == 2
            failure = _json_object_from_stderr(bytes(run_stderr))
            classification = failure.get("code") or failure.get("kind")
            assert classification == "unavailable"
            context_id = failure["context_id"]
            assert isinstance(context_id, str) and context_id
            completion_path = f"/api/v1/contexts/{context_id}/completion"
            wait = failure["wait"]
            read = failure["read"]
            assert isinstance(wait, dict)
            assert isinstance(read, dict)
            assert wait["context_id"] == context_id
            assert wait["path"] == completion_path
            assert wait["wait_for_result"] is True
            assert read["context_id"] == context_id
            assert read["path"] == completion_path
            assert read["wait_for_result"] is False
            host_log = (instance_dir / HOST_LOG_RELATIVE_PATH).read_text(
                encoding="utf-8"
            )
            assert _SHUTDOWN_COMPLETE in host_log, host_log[-4000:]
        finally:
            if run is not None and run.returncode is None:
                run.kill()
                with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await run.wait()
                await run.aclose()
            elif run is not None:
                await run.aclose()
            if host.returncode is None:
                host.kill()
                with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await host.wait()
            await host.aclose()
