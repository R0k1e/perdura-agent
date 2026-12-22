"""A download that outlives its ``timeout`` ends when that time is up.

The origin here never goes quiet: after a first block it sends one byte at an
interval far shorter than the declared time, so no gap between two reads ever
reaches a per-read timeout. Only a bound on the whole transfer ends it.

Driven through a real Agent whose background CodeRun awaits the download.
Its one settlement wakes a new inference after the timeout and directory cleanup.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import create_agent_context
from perdura.abi.execution.syscall import OperationOutcome
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId, OperationId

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
    reason="Emit one fixed download of the repr-quoted trickling fixture URL, then report the awaited outcome.",
)
def _download_program(origin: _TricklingOrigin):
    return code_tool_turn(
        "Download with a deadline and read its outcome.",
        f"""import json
from pathlib import Path

slow = await web.download(
    {origin.url!r},
    filename={_FILENAME!r},
    timeout={_DECLARED_SECONDS!r},
).handle()
try:
    await slow
    outcome = {{"raised": None, "category": None, "code": None}}
except Exception as exc:
    error = getattr(exc, "error", None)
    outcome = {{
        "raised": type(exc).__name__,
        "category": None if error is None else str(error.category.value),
        "code": None if error is None else str(error.code),
    }}
downloads = Path(me.agentdir) / "downloads"
report = {{
    "operation_id": str(slow.operation_id),
    "outcome": outcome,
    "left_in_downloads": sorted(path.name for path in downloads.iterdir()),
}}
(Path(me.agentdir) / "deadline-report.json").write_text(json.dumps(report), encoding="utf-8")
""",
        background=True,
        notify="always",
    )


@pytest.mark.anyio
async def test_a_trickling_download_times_out_at_its_declared_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with _TricklingOrigin() as origin:
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                _download_program(origin),
                "The download is running.",
                "The download ended.",
            ),
        ) as inference:
            async with open_lane_host(tmp_path) as host:
                started = await create_agent_context(
                    host.sdk, "download from an origin that never goes quiet"
                )
                context_id = ContextId(started.context_id)
                observed = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(context_id),
                    predicate=lambda state: any(
                        note.text == "The download ended."
                        for note in state.code_runs.notes
                    ),
                    what="the CodeRun reading the settled download",
                )
                (settled,) = observed.code_runs.settled
                assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
                assert await anyio.to_thread.run_sync(
                    origin.client_went_away.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                report = json.loads(
                    await host.read(
                        read_test_contextdir_file, context_id, "deadline-report.json"
                    )
                )
                operation = observed.operations.get(OperationId(report["operation_id"]))
                assert (
                    operation is not None
                    and operation.outcome is OperationOutcome.TIMED_OUT
                )
                (notification,) = [
                    item
                    for item in native_current_inputs(inference)
                    if "code_run_settled" in item
                ]
                assert notification["code_run_settled"] == str(
                    settled.claim.code_run_id
                )
                assert inference.request_count == 3
                assert report["outcome"] == {
                    "raised": "OperationTimedOut",
                    "category": "timeout",
                    "code": "web_download_timed_out",
                }
                assert report["left_in_downloads"] == []
