"""SIGTERM-GRACEFUL-001: `perdura run`'s local branch reacts to SIGTERM.

Real end-to-end proof of the SIGTERM-during-an-active-Step scenario: a real
`perdura run` subprocess, holding a Step
genuinely ACTIVE against a controllable local origin, receives a real SIGTERM
and still exits on its own with a terminal `RunResult` reflecting the kernel's own
GRACEFUL cancellation -- not the OS default immediate termination this change
replaces. `_watch_run_terminal`/`_watch_sigterm` (`run.py`) are only exercised
through this real process boundary, never imported directly, per the
specification's own `public_boundary` clause.

The ordinary (no-signal) case is already covered by
`test_external_run_contract.py`'s golden subprocess tests, which this change
leaves passing unmodified; this file adds only the new SIGTERM behavior.
"""

from __future__ import annotations

import json
import signal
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
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

# This test runs a real Step, which seeds a Task environment by rebuilding the
# `perdura` wheel -- and that build refuses without the Dashboard bundle the
# wheel force-includes. The dependency is declared rather than assumed present.
pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

_HELD_NAME = "held.bin"


class _HeldOrigin:
    """Local origin that accepts a request and holds it open until released.

    Gives the test a deterministic point at which the Task's Step is
    genuinely ACTIVE and blocked mid-execution, so the SIGTERM this test sends
    lands during real in-flight work rather than racing a guessed sleep.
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
    """Start a download this test controls the timing of, holding the Step
    genuinely ACTIVE until the test's own SIGTERM lands."""

    return execute_python_turn(
        "Starting a download that holds this Step active.",
        f"""held = await web.download({base_url + "/" + _HELD_NAME!r}, filename={_HELD_NAME!r})
report = {{"held_download_id": held.download_id}}
await held.get()""",
    )


async def _drain(stream: ByteReceiveStream, target: list[bytes]) -> None:
    try:
        while True:
            target.append(await stream.receive(65536))
    except anyio.EndOfStream:
        return


@pytest.mark.anyio
async def test_a_sigterm_during_an_active_step_requests_a_graceful_cancellation(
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
                    # Network on does not need a stored rule. The download
                    # still reaches the origin.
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
                        "the Step never reached the origin, so this run never "
                        "held a genuinely ACTIVE Step for SIGTERM to interrupt"
                    )

                    process.send_signal(signal.SIGTERM)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await process.wait()
            finally:
                if process.returncode is None:
                    process.kill()
                await process.aclose()

    # Cancellation leaves the goal pending with nothing failed: exit status 3.
    assert process.returncode == 3, b"".join(stderr_parts).decode(
        "utf-8", errors="replace"
    )[-4000:]

    stdout = b"".join(stdout_parts).decode("utf-8")
    result = json.loads(stdout)

    # A signal settles graceful Context cancellation and emits one report;
    # cancellation ends the execution while the goal remains pending.
    assert result["context_id"]
    assert "run_id" not in result
    assert result["status"] == "pending", stdout
    assert result["execution_status"] == "idle", stdout
    assert result["error"] is None, stdout
