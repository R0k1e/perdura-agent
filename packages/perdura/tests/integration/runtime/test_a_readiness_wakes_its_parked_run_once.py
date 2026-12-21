"""A background CodeRun settlement wakes one native inference, even during another inference."""

from __future__ import annotations

import threading
from ast import literal_eval
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import create_agent_context
from perdura.abi.execution.syscall import OperationOutcome
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import OperationId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.handles")

_ORIGIN_HOST = "0.0.0.0"
_FILENAME = "left-unread.bin"
_BODY = b"left unread\n"


class _HeldOrigin:
    """Answers one file once the test releases it."""

    def __init__(self) -> None:
        self.release = threading.Event()
        release = self.release

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(_BODY)))
                self.end_headers()
                self.wfile.write(_BODY)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((_ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://{_ORIGIN_HOST}:{self.port}/{_FILENAME}"

    def __enter__(self) -> _HeldOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self.release.set()
        self._server.shutdown()
        self._server.server_close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Start a fixed data download from the repr-quoted local origin.",
)
def _start_download(url: str):
    return code_tool_turn(
        "Start a download and await its result in the background.",
        f"transfer = await web.download({url!r}, filename={_FILENAME!r}).handle()\n"
        "from pathlib import Path\n"
        "path = await transfer\n"
        "(str(transfer.operation_id), Path(path).read_text())",
        background=True,
        notify="always",
    )


def _assert_one_wake(state: ContextState, inference: QueuedInferenceServer) -> None:
    assert inference.request_count == 3
    assert inference.exhausted_requests == 0
    (settled,) = state.code_runs.settled
    assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
    operation_id, contents = literal_eval(settled.value_excerpt)
    assert contents.encode("utf-8") == _BODY
    operation = state.operations.get(OperationId(operation_id))
    assert operation is not None and operation.outcome is OperationOutcome.SUCCEEDED
    (notification,) = [
        item for item in native_current_inputs(inference) if "code_run_settled" in item
    ]
    assert notification["code_run_settled"] == str(settled.claim.code_run_id)
    notes = state.code_runs.notes
    assert len(notes) == 2
    assert notes[0].input_message_id != notes[1].input_message_id


@pytest.mark.anyio
async def test_background_settlement_arriving_while_inference_is_idle_wakes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    with _HeldOrigin() as origin:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (
                _start_download(origin.url),
                "The transfer runs.",
                "One transfer is ready.",
            ),
        ) as inference:
            async with open_lane_host(store_root) as host:
                created = await create_agent_context(
                    host.sdk, "start a background transfer and await it"
                )
                context = str(created.context_id)
                server = host_server_state(host.app)
                waiting = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: bool(state.code_runs.running)
                    and any(
                        note.text == "The transfer runs."
                        for note in state.code_runs.notes
                    ),
                    what="the starting inference to end",
                )
                assert not waiting.code_runs.settled
                assert inference.request_count == 2
                origin.release.set()
                woken = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: any(
                        note.text == "One transfer is ready."
                        for note in state.code_runs.notes
                    ),
                    what="the readiness to wake one new inference",
                )
                _assert_one_wake(woken, inference)


class _HeldReturnInference(QueuedInferenceServer):
    """Hold the starting inference's final response until readiness commits."""

    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self.return_requested = threading.Event()
        self.release_return = threading.Event()
        self.selected = 0

    def _select_response(self) -> ScriptedTurn:
        self.selected += 1
        if self.selected == 2:
            self.return_requested.set()
            if not self.release_return.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("The returning response was never released")
        return super()._select_response()


@pytest.mark.anyio
async def test_background_settlement_during_an_inference_wakes_once_after_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    with _HeldOrigin() as download:
        start = _start_download(download.url)
        with _HeldReturnInference(
            (start, "The transfer runs.", "One transfer is ready.")
        ) as inference:
            await configure_local_provider(store_root, inference.port, monkeypatch)
            try:
                async with open_lane_host(store_root) as host:
                    created = await create_agent_context(
                        host.sdk, "end an inference while the download becomes ready"
                    )
                    context = str(created.context_id)
                    server = host_server_state(host.app)
                    assert await anyio.to_thread.run_sync(
                        inference.return_requested.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    download.release.set()
                    landed = await wait_for_context_state(
                        server,
                        context_id=context,
                        predicate=lambda state: len(state.code_runs.settled) == 1,
                        what="background settlement while the final inference response is held",
                    )
                    assert len(landed.code_runs.settled) == 1
                    assert landed.code_runs.settled[0].wakes
                    assert not landed.code_runs.notes
                    assert inference.request_count == 2
                    inference.release_return.set()
                    returned = await wait_for_context_state(
                        server,
                        context_id=context,
                        predicate=lambda state: any(
                            note.text == "One transfer is ready."
                            for note in state.code_runs.notes
                        ),
                        what="one readiness wake after the held inference ends",
                    )
                    _assert_one_wake(returned, inference)
            finally:
                inference.release_return.set()
