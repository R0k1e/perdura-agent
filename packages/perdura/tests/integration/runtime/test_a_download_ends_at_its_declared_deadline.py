"""A download that outlives its ``timeout`` ends when that time is up.

The origin here never goes quiet: after a first block it sends one byte at an
interval far shorter than the declared time, so no gap between two reads ever
reaches a per-read timeout. Only a bound on the whole transfer ends it.

Driven through a real Agent run that parks on the download, so what is asserted
is what the Agent was given: the readiness that woke it, what ``get()`` raised,
and what was left under its downloads directory.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anyio
import pytest
from helpers.grounded_work_prelude import (
    CLOSE_GROUNDED_WORK_PROGRAM,
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_object,
)
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.web")

_DECLARED_SECONDS = 5.0
_TRICKLE_INTERVAL_SECONDS = 0.2
_FIRST_BLOCK = b"x" * 16
_INCOMPLETE_BODY_LENGTH = 1 << 30
_FILENAME = "trickle.bin"


class _TricklingOrigin:
    """A local origin that keeps a response alive one byte at a time.

    It binds the unspecified address for the reason
    ``test_web_public_lifecycle.py`` gives: a Task reads every loopback
    spelling as its own network environment.
    """

    HOST = "0.0.0.0"

    def __init__(self) -> None:
        self.client_went_away = threading.Event()
        self._stop = threading.Event()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(_INCOMPLETE_BODY_LENGTH))
                self.end_headers()
                try:
                    self.wfile.write(_FIRST_BLOCK)
                    self.wfile.flush()
                    while not outer._stop.wait(_TRICKLE_INTERVAL_SECONDS):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                except OSError:
                    outer.client_went_away.set()
                    return

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((self.HOST, 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.HOST}:{self.port}/{_FILENAME}"

    def __enter__(self) -> _TricklingOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a web download from the repr-quoted trickling loopback origin with a fixed data filename/deadline, then wait and suspend; no dependency installer is involved.",
)
def _start_program(origin: _TricklingOrigin):
    return execute_python_turn(
        "Start the download and park until it is ready.",
        f"""slow = await web.download(
    {origin.url!r},
    filename={_FILENAME!r},
    timeout={_DECLARED_SECONDS!r},
)
await scenario_work.wait(slow)
await suspend()""",
    )


_AWAIT_READINESS_PROGRAM = execute_python_turn(
    "Observe the wait receipt without consuming the download's outcome.",
    """download_ready = any(
    item.meta["name"] == "handle.ready"
    and isinstance(item.gist, dict)
    and item.gist.get("operation_id") == str(slow.operation_id)
    for item in me.mailbox[me.step]
)
if not download_ready:
    await suspend()""",
)


_READ_PROGRAM = execute_python_turn(
    "Read the download the readiness announced.",
    """import os

try:
    await slow.get()
    outcome = {"raised": None, "category": None, "code": None}
except Exception as exc:
    error = getattr(exc, "error", None)
    outcome = {
        "raised": type(exc).__name__,
        "category": None if error is None else str(error.category.value),
        "code": None if error is None else str(error.code),
    }
downloads = os.path.join(str(me.agentdir), "downloads")
deadline_report = {
    "operation_id": str(slow.operation_id),
    "outcome": outcome,
    "left_in_downloads": sorted(os.listdir(downloads)),
}""",
)

_REPORT_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """return deadline_report""",
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_trickling_download_times_out_at_its_declared_deadline(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    with _TricklingOrigin() as origin:
        lane_inference.load(
            grounded_programs(
                _start_program(origin),
                _AWAIT_READINESS_PROGRAM,
                _READ_PROGRAM,
                CLOSE_GROUNDED_WORK_PROGRAM,
                _REPORT_PROGRAM,
            )
        )
        run = await execute_agent_program(
            host.sdk,
            "download from an origin that never goes quiet",
        )
        context_id = ContextId(run.context_id)
        steps = await host.read(read_test_context_steps, context_id)
        assert all(step.status == "completed" for step in steps), [
            (step.step_seq, step.status, step.error) for step in steps
        ]
        inputs = [
            await host.read(read_test_context_step_context, context_id, step.step_id)
            for step in steps
            if step.step_seq >= GROUNDED_WORK_PRELUDE_STEPS
        ]
        assert await anyio.to_thread.run_sync(
            origin.client_went_away.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )

        report = json_object(run.output, context="download deadline run output")
        readinesses = [
            item.message.data
            for snapshot in inputs
            for item in snapshot.mailbox_items or ()
            if str(item.message.meta.name) == "handle.ready"
            and isinstance(item.message.data, dict)
            and item.message.data["operation_id"] == report["operation_id"]
        ]

        (readiness,) = readinesses
        assert readiness["status"] == "timed_out"
        assert report["outcome"] == {
            "raised": "OperationTimedOut",
            "category": "timeout",
            "code": "web_download_timed_out",
        }
        assert report["left_in_downloads"] == []
