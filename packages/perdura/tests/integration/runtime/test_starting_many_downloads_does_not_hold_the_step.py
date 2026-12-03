"""Starting background downloads does not wait; reading them shares one settle.

The origin holds the slow responses until the Agent has started every
transfer, read the quick result, and observed the pending slow Handles.
The performance variant also measures start latency and the shared settle window.
"""

from __future__ import annotations

import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from helpers.grounded_work_prelude import (
    CLOSE_GROUNDED_WORK_PROGRAM,
    grounded_programs,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_object,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.web")

_SLOW_DOWNLOADS = 20
_BODY = b"download body"


class _Origin:
    """A local origin that holds its slow paths until the Agent reaches the release path.

    It binds the unspecified address for the reason
    ``test_web_public_lifecycle.py`` gives: a Task reads every loopback
    spelling as its own network environment.
    """

    HOST = "0.0.0.0"

    def __init__(self) -> None:
        self._release = threading.Event()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if "slow" in self.path:
                    outer._release.wait()
                if "release" in self.path:
                    outer._release.set()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(_BODY)))
                    self.end_headers()
                    self.wfile.write(_BODY)
                except OSError:
                    return

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((self.HOST, 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def url(self, name: str) -> str:
        return f"http://{self.HOST}:{self.port}/{name}.bin"

    def __enter__(self) -> _Origin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._release.set()
        self._server.shutdown()
        self._server.server_close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one web download from the repr-quoted loopback origin with a fixed data filename, then wait for it and suspend; no dependency installer is involved.",
)
def _quick_program(origin: _Origin):
    # The quick result is read in the next Step, once the Work wait has seen
    # it settle: an Agent Step's get() waits five seconds and then refuses,
    # and a loaded machine can take longer than that to finish a transfer.
    return execute_python_turn(
        "Download the quick file and wait for it.",
        f"""quick = await web.download({origin.url("quick")!r}, filename="quick.bin")
await scenario_work.wait(quick)
await suspend()""",
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit web downloads from the repr-quoted loopback origin with fixed data filenames, time the starts and the reads, then wait and suspend; no dependency installer is involved.",
)
def _start_program(origin: _Origin, measure: bool):
    slow_urls = [origin.url(f"slow-{index}") for index in range(_SLOW_DOWNLOADS)]
    return execute_python_turn(
        "Start every slow download, then try to read each once.",
        f"""import os
import time

measure = {measure!r}
quick_size = os.path.getsize(await quick.get())
started_at = time.monotonic() if measure else None
slow = []
for index, url in enumerate({slow_urls!r}):
    slow.append(await web.download(url, filename=f"slow-{{index}}.bin"))
start_seconds = time.monotonic() - started_at if measure else None

read_at = time.monotonic() if measure else None
refusals = []
for download in slow:
    try:
        await download.get()
        refusals.append(None)
    except Exception as exc:
        refusals.append(type(exc).__name__)
read_seconds = time.monotonic() - read_at if measure else None
await scenario_work.wait(slow)
await web.download({origin.url("release")!r}, filename="release.bin")
await suspend()""",
    )


_READ_PROGRAM = execute_python_turn(
    "Read all the slow downloads after their shared wait resolves.",
    """import os

report = {
    "start_seconds": start_seconds,
    "read_seconds": read_seconds,
    "handles": len({str(download.operation_id) for download in slow}),
    "quick_size": quick_size,
    "refusals": refusals,
    "sizes": [os.path.getsize(await download.get()) for download in slow],
}""",
)

_REPORT_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """return report""",
)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "measure",
    [
        pytest.param(False, id="ordering"),
        pytest.param(True, marks=pytest.mark.performance, id="budget"),
    ],
)
async def test_starting_downloads_returns_handles_without_waiting(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    measure: bool,
) -> None:
    with _Origin() as origin:
        lane_inference.load(
            grounded_programs(
                _quick_program(origin),
                _start_program(origin, measure),
                _READ_PROGRAM,
                CLOSE_GROUNDED_WORK_PROGRAM,
                _REPORT_PROGRAM,
            )
        )
        run = await execute_agent_program(host.sdk, "start many slow downloads")
        report = json_object(run.output, context="many downloads run output")

    assert report["handles"] == _SLOW_DOWNLOADS
    assert report["quick_size"] == len(_BODY)
    assert report["refusals"] == ["HandleNotReady"] * _SLOW_DOWNLOADS
    assert report["sizes"] == [len(_BODY)] * _SLOW_DOWNLOADS
    if measure:
        with (
            Path(__file__).resolve().parents[5]
            / "tools/perdura_development/config/budgets.toml"
        ).open("rb") as stream:
            budget = tomllib.load(stream)["many_downloads"]
        start_seconds = report["start_seconds"]
        read_seconds = report["read_seconds"]
        assert isinstance(start_seconds, float)
        assert isinstance(read_seconds, float)
        print(f"many_downloads starts={start_seconds:.6f}s reads={read_seconds:.6f}s")
        assert start_seconds < budget["start_seconds"], start_seconds
        assert read_seconds < budget["read_seconds"], read_seconds
