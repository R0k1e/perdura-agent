"""`perdura run` that opened its own Host answers a SIGTERM with a result.

A real `perdura run` process waits while its Agent's code holds a request
against a local origin. A real SIGTERM cancels the Context's work, and the
process still states one result and exits on its own.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from anyio.abc import ByteReceiveStream
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_HELD_NAME = "held.bin"


class _HeldOrigin:
    """Local origin that accepts a request and holds it open until released.

    The signal then lands while the Agent's code is running.
    """

    ORIGIN_HOST = "0.0.0.0"

    def __init__(self) -> None:
        self.request_started = threading.Event()
        self._release = threading.Event()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.request_started.set()
                outer._release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((self.ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{self.ORIGIN_HOST}:{self.port}"

    def __enter__(self) -> _HeldOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._release.set()
        self._server.shutdown()
        self._server.server_close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit only a fixture data download and its handle ID report, interpolating repr-quoted origin URL and fixed filename; no package or interpreter installation is generated.",
)
def _held_step_code(base_url: str) -> ExecutePythonTurn:
    """Send a message, then wait for a download that the origin holds."""

    return execute_python_turn(
        "Start a download and wait for it.",
        f"""await me.dashboard.send("Downloading.")
held = await web.download({base_url + "/" + _HELD_NAME!r}, filename={_HELD_NAME!r})
await held.get()""",
    )


async def _drain(stream: ByteReceiveStream, target: list[bytes]) -> None:
    try:
        while True:
            target.append(await stream.receive(65536))
    except anyio.EndOfStream:
        return


@pytest.mark.anyio
async def test_a_sigterm_during_running_code_states_a_cancelled_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    env = host_subprocess_environment(
        PERDURA_INSTANCE_DIR=str(store_root),
        OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
    )

    with _HeldOrigin() as origin:
        with QueuedInferenceServer((_held_step_code(origin.base_url),)) as inference:
            await configure_local_provider(store_root, inference.port, monkeypatch)

            process = await anyio.open_process(
                [
                    "uv",
                    "run",
                    "--no-sync",
                    "perdura",
                    "run",
                    "start a held download",
                    "--model",
                    SCRIPTED_MODEL_ID,
                    "--mcp-servers",
                    "[]",
                ],
                env=env,
            )
            stdout_parts: list[bytes] = []
            stderr_parts: list[bytes] = []
            try:
                async with anyio.create_task_group() as drain_group:
                    if process.stdout is not None:
                        drain_group.start_soon(_drain, process.stdout, stdout_parts)
                    if process.stderr is not None:
                        drain_group.start_soon(_drain, process.stderr, stderr_parts)

                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await to_thread.run_sync(
                            origin.request_started.wait,
                            RUNTIME_OBSERVATION_BUDGET_SECONDS,
                        )
                    assert origin.request_started.is_set(), (
                        "the Agent's code never reached the origin"
                    )

                    process.send_signal(signal.SIGTERM)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await process.wait()
            finally:
                if process.returncode is None:
                    process.kill()
                await process.aclose()

    assert process.returncode == 3, b"".join(stderr_parts).decode(
        "utf-8", errors="replace"
    )[-4000:]

    result = json.loads(b"".join(stdout_parts))
    assert result["context_id"]
    assert (result["outcome"], result["answer"]) == ("cancelled", "Downloading.")
    assert result["error"] is None


@pytest.mark.anyio
async def test_ctrl_c_ends_a_run_whose_command_and_timer_never_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The terminal signals the whole process group, as here."""

    store_root = tmp_path / "instance"
    marker = f"endless-{tmp_path.name}"
    with QueuedInferenceServer(
        (
            code_tool_turn(
                "Serve.",
                "await events.subscribe("
                "events.source.timer.every(3600), name='Hourly check')\n"
                "await me.dashboard.send('Serving.')\n"
                f"await shell.spawn(['sh', '-c', 'sleep 3600; : {marker}'])",
                background=True,
            ),
            "The server runs.",
        )
    ) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        process = await anyio.open_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "run",
                "serve",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
            ],
            env=host_subprocess_environment(
                PERDURA_INSTANCE_DIR=str(store_root),
                OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
            ),
            start_new_session=True,
        )
        stdout_parts: list[bytes] = []
        stderr_parts: list[bytes] = []
        try:
            assert process.stdout is not None and process.stderr is not None
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with anyio.create_task_group() as draining:
                    draining.start_soon(_drain, process.stdout, stdout_parts)
                    draining.start_soon(_drain, process.stderr, stderr_parts)
                    assert await to_thread.run_sync(
                        inference.all_scripted_responses_sent.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    while not await _runs(marker):
                        await anyio.sleep(0.1)
                    os.killpg(process.pid, signal.SIGINT)
                    await process.wait()
        finally:
            if process.returncode is None:
                process.kill()
            await process.aclose()
    assert process.returncode == 3, b"".join(stderr_parts)[-4000:]
    result = json.loads(b"".join(stdout_parts))
    assert (result["outcome"], result["answer"]) == ("cancelled", "Serving.")
    assert result["remaining"] == [
        {"kind": "timer", "name": "Hourly check", "stops_with_run": True}
    ]
    assert not await _runs(marker)


async def _runs(marker: str) -> bool:
    listed = await anyio.run_process(
        ["ps", "-Awwo", "args"], env=host_subprocess_environment()
    )
    return marker.encode() in listed.stdout
