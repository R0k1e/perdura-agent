"""`perdura run` stdout is one `RunResult`, even with work still in flight.

An external eval framework reads this process's output and parses one
`RunResult` out of it. Two defects used to break exactly that:

1. A background Handle completion that outlived its Job let asyncio's
   default handler report `Task exception was never retrieved` after the
   run had already printed its result, destroying one production run's
   whole token and cost accounting when a consumer merged the streams
   (`2>&1`).
2. Host shutdown of a still-running Shell session ended in a
   `CancelledError` after the CLI had obtained the result but before it
   printed it, so the process exited 1 with no `RunResult`. Measured on
   macOS, what reproduces is the report that the session's bash "died
   unexpectedly" when Host shutdown stopped it.

`test_a_completion_task_does_not_outlive_its_job.py` states the runtime
contract for (1). Teardown failing after the result exists is held by
`test_a_run_reports_its_outcome_despite_teardown.py` for (2). This file
states both consequences at the boundary that actually has them: one real
`perdura run` subprocess whose Step leaves both a transfer and a Shell command
in flight, each consequence checked under its own assertion message.

Where the report lands was measured, not assumed. `configure_process_logging`
gives loguru a `sys.stderr` sink while the `RunResult` goes to stdout through
`typer.echo`. stdout still parsed as one clean `RunResult`; the asyncio
report appeared only in the merged stream.

What is *not* asserted here is that the transfer was stopped. This origin
never sends a response head, so no partial file is ever created and its
absence would be true either way;
`test_a_completion_task_does_not_outlive_its_job.py` states that contract
against a transfer whose origin does answer.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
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

_RUN_TIMEOUT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS
_HELD_NAME = "held.bin"

# What asyncio's default handler says when a fire-and-forget task ends with an
# exception nobody retrieved, and when one is still pending at loop close.
# Either reaching a consumer's stream is the defect this file guards.
_ASYNCIO_TASK_REPORTS = (
    "Task exception was never retrieved",
    "Task was destroyed but it is pending",
)

# Names the unexpected-death report this file guards; stopping a session as
# part of Host shutdown is an expected stop and states nothing of the kind.
_UNEXPECTED_DEATH_REPORT = "died unexpectedly"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixture data download with repr-quoted URL and filename, a fixed bash sleep 600 timer, and a JSON handle report; the shell argv contains no downloader or package installer.",
)
def _leave_a_transfer_and_a_command_in_flight_code(base_url: str) -> ExecutePythonTurn:
    """Start a transfer and a long Shell command, then return with both open.

    The leading intent line is required: a NORMAL-mode completion with no
    one-line summary beside the native execute_python call is retried forever.
    """

    return execute_python_turn(
        "Starting a transfer and a long command that outlive this run.",
        f"""held = await web.download({base_url + "/" + _HELD_NAME!r}, filename={_HELD_NAME!r}).handle()
session = await shell.new_session()
running = await session.spawn(["bash", "-c", "sleep 600"]).handle()
report = {{
    "held_download_id": held.download_id,
    "running_operation": str(running.operation_id),
}}
"""
        + written_report_return(),
    )


class _NeverAnsweringOrigin:
    """Local origin that accepts the request and never answers it.

    Binds the unspecified address rather than loopback because a Task reads
    every loopback spelling as its own network environment, so an endpoint the
    Web tool must hold a Network permission for cannot be one of them.
    """

    ORIGIN_HOST = "0.0.0.0"

    def __init__(self) -> None:
        self.request_started = threading.Event()
        self._stopping = threading.Event()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.request_started.set()
                outer._stopping.wait(timeout=_RUN_TIMEOUT_SECONDS)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((self.ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{self.ORIGIN_HOST}:{self.port}"

    def __enter__(self) -> _NeverAnsweringOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._stopping.set()
        self._server.shutdown()
        self._server.server_close()


async def _run_one_shot(
    store_root: Path, prompt: str, *, origin: _NeverAnsweringOrigin
) -> tuple[int, str, str]:
    """Run `perdura run` exactly as a consumer does; return its two streams."""

    env = host_subprocess_environment(
        PERDURA_INSTANCE_DIR=str(store_root),
        OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
    )
    completed = await anyio.run_process(
        [
            "uv",
            "run",
            "--no-sync",
            "perdura",
            "run",
            prompt,
            "--model",
            SCRIPTED_MODEL_ID,
            "--mcp-servers",
            "[]",
            # Network on does not need a stored rule. The download still
            # reaches the origin.
        ],
        env=env,
        check=False,
    )
    return (
        completed.returncode,
        completed.stdout.decode("utf-8"),
        completed.stderr.decode("utf-8"),
    )


@pytest.mark.anyio
async def test_a_run_that_leaves_work_in_flight_prints_only_its_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"

    with _NeverAnsweringOrigin() as origin:
        with QueuedInferenceServer(
            (_leave_a_transfer_and_a_command_in_flight_code(origin.base_url),),
        ) as inference:
            await configure_local_provider(store_root, inference.port, monkeypatch)
            returncode, stdout, stderr = await _run_one_shot(
                store_root,
                "start a transfer and a command and return",
                origin=origin,
            )

    assert origin.request_started.is_set(), (
        "the Step never reached the origin, so no transfer was in flight when "
        "its Job closed and this run proves nothing"
    )
    assert returncode == 0, (
        "Host shutdown of the still-running Shell session ended the process "
        "without its RunResult",
        stderr[-4000:],
    )

    # The stdout contract: exactly one RunResult document, parsed whole, the
    # way `perdura run`'s own consumers parse it.
    result = json.loads(stdout)
    assert result["status"] == "returned", stdout
    assert result["context_id"]
    assert "run_id" not in result

    # The merged reading, which is what an eval harness running `2>&1` gets.
    merged = stdout + stderr
    asyncio_reports_reaching_a_consumer = tuple(
        report for report in _ASYNCIO_TASK_REPORTS if report in merged
    )
    assert asyncio_reports_reaching_a_consumer == (), (
        "the in-flight transfer's completion outlived its Job and reached the "
        "consumer's stream",
        asyncio_reports_reaching_a_consumer,
    )
    assert _UNEXPECTED_DEATH_REPORT not in merged, (
        "Host shutdown reported the Shell session it stopped as an unexpected death",
        stderr[-4000:],
    )
