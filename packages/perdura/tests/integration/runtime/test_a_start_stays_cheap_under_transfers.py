"""Starting a background download costs the same while transfers are running.

The ordering case holds fifty streams open until all fifty start calls have
returned their Handles. The performance case compares idle starts with the
last ten starts during a burst of fifty streaming transfers.
"""

from __future__ import annotations

import statistics
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from helpers.queued_inference import (
    WAIT_FOR_RESULT_SECONDS,
    code_tool_turn,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.app import code_run_submission
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.web")

_IDLE_STARTS = 5
_IN_FLIGHT = 50
_MEASURED_STARTS = 10
_BLOCK = b"s" * 16384
_STREAM_BLOCKS = 256
_BLOCK_GAP_SECONDS = 0.02


class _Server(ThreadingHTTPServer):
    request_queue_size = 128


class _Origin:
    """A local origin that streams a body in blocks with a gap between them.

    It binds the unspecified address for the reason
    ``test_web_public_lifecycle.py`` gives: a Task reads every loopback
    spelling as its own network environment.
    """

    HOST = "0.0.0.0"

    def __init__(self, *, measure: bool) -> None:
        self._stop = threading.Event()
        self._streams = threading.Condition()
        self._active = 0
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                streaming = "busy" in self.path
                if "ready" in self.path:
                    with outer._streams:
                        confirmed = outer._streams.wait_for(
                            lambda: outer._active >= _IN_FLIGHT or outer._stop.is_set(),
                            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                        )
                    if not confirmed or outer._stop.is_set():
                        self.send_error(503)
                        return
                if streaming:
                    with outer._streams:
                        outer._active += 1
                        outer._streams.notify_all()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    blocks = _STREAM_BLOCKS if streaming else 1
                    self.send_header("Content-Length", str(len(_BLOCK) * blocks))
                    self.end_headers()
                    for _ in range(blocks):
                        self.wfile.write(_BLOCK)
                        self.wfile.flush()
                        if streaming and not measure:
                            outer._stop.wait()
                            return
                        if not streaming or outer._stop.wait(_BLOCK_GAP_SECONDS):
                            return
                except OSError:
                    return
                finally:
                    if streaming:
                        with outer._streams:
                            outer._active -= 1

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = _Server((self.HOST, 0), _Handler)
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
        self._stop.set()
        with self._streams:
            self._streams.notify_all()
        self._server.shutdown()
        self._server.server_close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit web downloads from the repr-quoted loopback origin with fixed data filenames and optionally record their start times; no dependency installer is involved.",
)
def _start_program(origin: _Origin, *, measure: bool):
    idle_urls = (
        [origin.url(f"quick-{index}") for index in range(_IDLE_STARTS)]
        if measure
        else []
    )
    busy_urls = [origin.url(f"busy-{index}") for index in range(_IN_FLIGHT)]
    return code_tool_turn(
        "Start fifty background transfers.",
        f"""import time

idle = []
for index, url in enumerate({idle_urls!r}):
    began = time.monotonic()
    await web.download(url, filename=f"quick-{{index}}.bin", timeout=120).handle()
    idle.append(time.monotonic() - began)

handles = []
busy = []
for index, url in enumerate({busy_urls!r}):
    if {measure!r}:
        began = time.monotonic()
    handles.append(
        await web.download(
            url, filename=f"busy-{{index}}.bin", timeout=120
        ).handle()
    )
    if {measure!r}:
        busy.append(time.monotonic() - began)

distinct = len({{str(handle.operation_id) for handle in handles}})
streams_started = False
if not {measure!r}:
    ready = await web.download(
        {origin.url("ready")!r}, filename="ready.bin", timeout=120
    ).handle()""",
        wait=WAIT_FOR_RESULT_SECONDS,
    )


_VERIFY_ORDERING = code_tool_turn(
    "Verify all streams started before releasing them.",
    """await ready
streams_started = True""",
    wait=WAIT_FOR_RESULT_SECONDS,
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Writes the fixed transfer timing report as JSON using the native report helper.",
)
def _report_program():
    return code_tool_turn(
        "Report the results.",
        """report = {"idle": idle, "busy": busy, "distinct": distinct, "streams_started": streams_started}
"""
        + written_report_return(),
        wait=WAIT_FOR_RESULT_SECONDS,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "measure",
    [
        pytest.param(False, id="ordering"),
        pytest.param(True, marks=pytest.mark.performance, id="budget"),
    ],
)
async def test_a_start_costs_the_same_while_transfers_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    measure: bool,
) -> None:
    # Each program reads names the one before it bound, however long that took.
    monkeypatch.setattr(code_run_submission, "DEFAULT_CODE_WAIT_SECONDS", 0.0)
    with _Origin(measure=measure) as origin:
        verification = () if measure else (_VERIFY_ORDERING,)
        async with scripted_agent_host(
            store_root=tmp_path,
            monkeypatch=monkeypatch,
            responses=(
                _start_program(origin, measure=measure),
                *verification,
                _report_program(),
            ),
        ) as (client, _inference):
            run = await execute_agent_program(client, "start downloads under load")
            assert run.output is True
            report = await read_written_json_object(
                tmp_path, ContextId(run.context_id), context="start latency run output"
            )

    assert report["distinct"] == _IN_FLIGHT
    if not measure:
        assert report["streams_started"] is True
        return
    idle = report["idle"]
    busy = report["busy"]
    assert isinstance(idle, list)
    assert isinstance(busy, list)
    assert len(idle) == _IDLE_STARTS
    assert len(busy) == _IN_FLIGHT
    idle_median = statistics.median(float(value) for value in idle)
    loaded_median = statistics.median(
        float(value) for value in busy[-_MEASURED_STARTS:]
    )
    with (
        Path(__file__).resolve().parents[5]
        / "tools/perdura_development/config/budgets.toml"
    ).open("rb") as stream:
        budget = tomllib.load(stream)["download_start"]
    limit = idle_median * budget["loaded_to_idle_ratio"] + budget["allowance_seconds"]
    print(
        f"download_start idle={idle_median:.6f}s loaded={loaded_median:.6f}s limit={limit:.6f}s"
    )
    assert loaded_median <= limit, (
        idle_median,
        loaded_median,
        limit,
    )
