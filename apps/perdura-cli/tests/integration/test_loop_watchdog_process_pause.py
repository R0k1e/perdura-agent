"""Real-process regression for watchdog observation after host suspension."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import anyio
import httpx
import pytest
from anyio.abc import Process
from anyio.streams.text import TextReceiveStream
from helpers.queued_inference import reserve_local_port
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.infra.runtime.instance_lock import (
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS

_STALL_SECONDS = 2.0
_PROCESS_STOP_MULTIPLIER = 4.0
_TERMINATE_GRACE_SECONDS = HOST_STOP_DEADLINE_SECONDS


def _record_output_line(
    line: str,
    lines: list[str],
    ready: anyio.Event,
    incident: anyio.Event,
    observing: anyio.Event,
    observed_lines: list[str],
) -> None:
    lines.append(line)
    if "[api] resident ApplicationServices ready" in line:
        ready.set()
    if observing.is_set():
        observed_lines.append(line)
        if "[loop_watchdog]" in line:
            incident.set()


async def _consume_output(
    stream: TextReceiveStream,
    lines: list[str],
    ready: anyio.Event,
    incident: anyio.Event,
    observing: anyio.Event,
    observed_lines: list[str],
) -> None:
    buffer = ""
    while True:
        try:
            buffer += await stream.receive()
        except anyio.EndOfStream:
            if buffer:
                _record_output_line(
                    buffer, lines, ready, incident, observing, observed_lines
                )
            return
        while "\n" in buffer:
            line, _, buffer = buffer.partition("\n")
            _record_output_line(
                f"{line}\n", lines, ready, incident, observing, observed_lines
            )


async def _terminate_process(process: Process) -> None:
    with anyio.CancelScope(shield=True):
        if process.returncode is None:
            os.kill(process.pid, signal.SIGCONT)
            process.terminate()
            with anyio.move_on_after(_TERMINATE_GRACE_SECONDS):
                await process.wait()
            if process.returncode is None:
                process.kill()
                await process.wait()


async def _exercise_watchdog(tmp_path: Path) -> None:
    instance_dir = tmp_path / "instance"
    port = reserve_local_port()
    environment = host_subprocess_environment(
        PERDURA_INSTANCE_DIR=str(instance_dir),
        PERDURA_LOOP_WATCHDOG_STALL_SECONDS=str(_STALL_SECONDS),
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
    if process.stdout is None:
        await process.aclose()
        raise RuntimeError("watchdog regression requires a process output pipe")

    lines: list[str] = []
    ready = anyio.Event()
    incident = anyio.Event()
    observing = anyio.Event()
    observed_lines: list[str] = []
    output_stream = TextReceiveStream(process.stdout)
    try:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(
                _consume_output,
                output_stream,
                lines,
                ready,
                incident,
                observing,
                observed_lines,
            )
            try:
                with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await ready.wait()
                if not ready.is_set():
                    output = "".join(lines)
                    raise AssertionError(
                        "perdura start did not publish readiness output; "
                        f"output_tail={output[-4000:]!r}"
                    )

                observing.set()
                # `perdura start` supervises; the Host is its child that holds the lock.
                host = read_instance_lock_holder(instance_lock_path(instance_dir))
                assert host is not None
                os.kill(host.pid, signal.SIGSTOP)
                await anyio.sleep(_STALL_SECONDS * _PROCESS_STOP_MULTIPLIER)
                os.kill(host.pid, signal.SIGCONT)

                with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await incident.wait()
                if not incident.is_set():
                    output = "".join(lines)
                    raise AssertionError(
                        "watchdog did not publish an incident after process continuation; "
                        f"output_tail={output[-4000:]!r}"
                    )

                output = "".join(observed_lines)
                watchdog_lines = tuple(
                    line for line in observed_lines if "[loop_watchdog]" in line
                )
                # A report made while the heartbeat was still overdue is
                # followed by the one line that closes it, which is not a second
                # incident and may already have arrived.
                closing = tuple(
                    line
                    for line in watchdog_lines
                    if "[loop_watchdog] heartbeat recovered;" in line
                )
                if len(closing) > 1 or len(watchdog_lines) - len(closing) != 1:
                    raise AssertionError(
                        "watchdog emitted more than one incident for the stopped generation; "
                        f"watchdog_lines={watchdog_lines!r}"
                    )
                if "[loop_watchdog] watchdog observer was delayed" not in output:
                    raise AssertionError(
                        "watchdog incident did not classify observer delay; "
                        f"output_tail={output[-4000:]!r}"
                    )
                if "lag_seconds=-" in output:
                    raise AssertionError(
                        f"watchdog reported a negative lag after recovery; output={output!r}"
                    )
                if "observer_delay_seconds=" not in output:
                    raise AssertionError(
                        f"watchdog incident omitted observer delay; output={output!r}"
                    )
                if "historical thread stacks unavailable" not in output:
                    raise AssertionError(
                        f"watchdog incident omitted stack-history boundary; output={output!r}"
                    )
                if "Thread " in output:
                    raise AssertionError(
                        f"delayed observer emitted a misleading stack dump; output={output!r}"
                    )

                async with httpx.AsyncClient() as client:
                    health = await client.get(
                        f"http://127.0.0.1:{port}/health",
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                if health.status_code != 200:
                    raise AssertionError(
                        f"health endpoint failed after watchdog observation; status={health.status_code}"
                    )
            finally:
                await _terminate_process(process)
    finally:
        await process.aclose()


def test_stopped_host_reports_observer_delay_without_idle_dump(tmp_path: Path) -> None:
    anyio.run(_exercise_watchdog, tmp_path)


pytestmark = pytest.mark.contract_family("cli.public")
