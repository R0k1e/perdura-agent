"""A goal the Agent settled is not woken by a Handle it left unread.

A Step starts a download and returns before reading it. When the transfer
finishes, its `handle.ready` is delivered, but it admits no execution and asks
the model nothing: the goal's work is over. The next actionable input -- here a
person's message -- admits one execution whose mailbox shows that readiness.
Before the goal settles, the same readiness still wakes a parked execution.

Everything is the real public path: the HTTP SDK, a real sandbox, the real Web
tool and a local origin whose answer the test releases.
"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    read_written_json_object,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.sdk import (
    ChannelId,
    Client,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.handles")

_ORIGIN_HOST = "0.0.0.0"
_FILENAME = "left-unread.bin"
_BODY = b"left unread\n"
_HANDLE_READY = "handle.ready"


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
    reason="Emit one fixture data download with repr-quoted URL and fixed filename, then either a JSON operation-ID report and return or a suspend; no dependency resolver or installer is generated.",
)
def _start_download(url: str, *, then_return: bool) -> ExecutePythonTurn:
    start = (
        f"transfer = await web.download({url!r}, filename={_FILENAME!r}).handle()\n"
        'report = {"operation_id": str(transfer.operation_id)}\n'
    )
    if then_return:
        return execute_python_turn(
            "Starting a transfer and returning.", start + written_report_return()
        )
    return execute_python_turn(
        "Starting a transfer and waiting for it.",
        # The same report, with the park in place of the return.
        start
        + written_report_return(return_value=None).removesuffix("return\n")
        + "await suspend()\n",
    )


_RETURN = execute_python_turn("Done.", "return True\n")


def _readiness_ids(state: ContextState) -> tuple[str, ...]:
    return tuple(
        str(frame.message_id) for frame in state.inbox.frames_named(HANDLE_READY)
    )


def _settled(state: ContextState, runs: int) -> bool:
    return (
        len(state.runs) == runs
        and state.record.goal_outcome is not None
        and state.runs[-1].phase is RunPhase.SUCCEEDED
    )


@asynccontextmanager
async def _host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: tuple[ScriptedTurn, ...],
) -> AsyncIterator[tuple[Client, QueuedInferenceServer, object]]:
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                yield client, inference, host_server_state(app)


async def _mailbox_readiness(store_root: Path, context_id: str) -> tuple[str, ...]:
    """The `handle.ready` operation ids the last Step's mailbox showed."""

    steps = await read_test_context_steps(store_root, SdkContextId(context_id))
    step_context = await read_test_context_step_context(
        store_root, SdkContextId(context_id), steps[-1].step_id
    )
    return tuple(
        str(item.message.data["operation_id"])
        for item in step_context.mailbox_items
        if str(item.message.meta.name) == _HANDLE_READY
        and isinstance(item.message.data, dict)
    )


@pytest.mark.anyio
async def test_a_returned_goal_is_not_woken_by_its_unread_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _HeldOrigin() as origin:
        async with _host(
            store_root,
            monkeypatch,
            (_start_download(origin.url, then_return=True), _RETURN),
        ) as (client, inference, host):
            created = await create_agent_context(
                client,
                "start a transfer and return before it lands",
            )
            context_id = str(created.context_id)
            await wait_for_context_state(
                host,
                context_id=context_id,
                predicate=lambda state: _settled(state, runs=1),
                what="the first execution to return",
            )
            report = await read_written_json_object(
                store_root, created.context_id, context="returned transfer report"
            )
            operation_id = report["operation_id"]

            origin.release.set()
            landed = await wait_for_context_state(
                host,
                context_id=context_id,
                predicate=lambda state: bool(_readiness_ids(state)),
                what="the unread download's readiness to be delivered",
            )
            assert inference.request_count == 1

            sent = await client.channels.send_message(
                SdkContextId(context_id),
                ChannelId(created.channel_id),
                MessageRequest(message="Anything else?"),
                idempotency_key=IdempotencyKey("inbound:after-the-return"),
            )
            assert isinstance(sent, Success), sent
            after = await wait_for_context_state(
                host,
                context_id=context_id,
                predicate=lambda state: len(state.runs) >= 2
                and state.runs[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
                what="the person's message to be answered",
            )

            # The readiness was delivered before the message and admitted
            # nothing: the one later execution is the message's.
            assert len(after.runs) == 2
            assert after.runs[1].invocation.communication_origin is not None
            assert after.runs[1].invocation.wake_message_id not in _readiness_ids(
                landed
            )
            assert inference.request_count == 2
            assert inference.exhausted_requests == 0
            assert await _mailbox_readiness(store_root, context_id) == (operation_id,)


@pytest.mark.anyio
async def test_readiness_arriving_while_parked_wakes_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _HeldOrigin() as origin:
        async with _host(
            store_root,
            monkeypatch,
            (_start_download(origin.url, then_return=False), _RETURN),
        ) as (client, inference, host):
            created = await create_agent_context(
                client,
                "start a transfer and wait for it",
            )
            context_id = str(created.context_id)
            await wait_for_context_state(
                host,
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the first execution to park on its download",
            )
            report = await read_written_json_object(
                store_root, created.context_id, context="parked transfer report"
            )

            assert inference.request_count == 1
            origin.release.set()
            woken = await wait_for_context_state(
                host,
                context_id=context_id,
                predicate=lambda state: _settled(state, runs=2),
                what="the readiness to wake the parked goal",
            )

            assert len(woken.runs) == 2
            assert len(_readiness_ids(woken)) == 1
            assert woken.runs[1].invocation.wake_message_id in _readiness_ids(woken)
            assert inference.exhausted_requests == 0
            assert inference.request_count == 2
            assert await _mailbox_readiness(store_root, context_id) == (
                report["operation_id"],
            )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Start one download from a repr-quoted fixture URL with a fixed filename; no dependency installation or executable input is interpolated.",
)
def _start_unread_download(url: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Start a download and leave its result unread.",
        f"transfer = await web.download({url!r}, filename={_FILENAME!r}).handle()\n",
    )


class _HeldReturnInference(QueuedInferenceServer):
    """Hold the returning Step's model response until readiness commits."""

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
async def test_readiness_during_the_returning_step_does_not_reopen_the_goal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _HeldOrigin() as download:
        start = _start_unread_download(download.url)
        returning = execute_python_turn("Return the goal value.", "return 'done'\n")
        with _HeldReturnInference((start, returning, _RETURN, _RETURN)) as inference:
            await configure_local_provider(store_root, inference.port, monkeypatch)
            app = create_test_http_app(store_root)
            try:
                async with app.router.lifespan_context(app):
                    async with Client.connect(
                        "http://perdura.test",
                        transport=httpx.ASGITransport(app=app),
                        token=http_app_token(app),
                    ) as client:
                        host = host_server_state(app)
                        created = await create_agent_context(
                            client,
                            "return while an earlier download becomes ready",
                        )
                        context_id = str(created.context_id)
                        assert await anyio.to_thread.run_sync(
                            inference.return_requested.wait,
                            RUNTIME_OBSERVATION_BUDGET_SECONDS,
                        )
                        download.release.set()
                        landed = await wait_for_context_state(
                            host,
                            context_id=context_id,
                            predicate=lambda state: bool(_readiness_ids(state)),
                            what="download readiness before the return commits",
                        )
                        assert landed.record.goal_outcome is None
                        assert landed.steps[-1].terminal is None
                        readiness = _readiness_ids(landed)
                        assert len(readiness) == 1
                        ready_payload = landed.inbox.frame(
                            next(
                                item.message_id
                                for item in landed.inbox.deliveries
                                if str(item.message_id) == readiness[0]
                            )
                        ).payload
                        assert isinstance(ready_payload, dict)
                        operation_id = ready_payload["operation_id"]
                        inference.release_return.set()
                        returned = await wait_for_context_state(
                            host,
                            context_id=context_id,
                            predicate=lambda state: state.record.lifecycle
                            is ContextLifecycle.CLOSED,
                            what="the returned workspace to be reclaimed",
                        )
                        assert len(returned.runs) == 1
                        assert returned.runs[0].phase is RunPhase.SUCCEEDED
                        outcome = returned.record.goal_outcome
                        assert isinstance(outcome, ContextGoalReturned)
                        assert outcome.public_projection is not None
                        assert outcome.public_projection.value == "done"
                        assert set(readiness) <= {
                            str(item.message_id)
                            for item in returned.inbox.pending(
                                returned.runs[0].invocation.run_id
                            )
                        }
                        result = await client.contexts.result(
                            SdkContextId(context_id), wait_for_result=False
                        )
                        assert isinstance(result, Success), result
                        assert result.unwrap().output == "done"
                        sent = await client.channels.send_message(
                            SdkContextId(context_id),
                            ChannelId(created.channel_id),
                            MessageRequest(message="Read the retained readiness."),
                            idempotency_key=IdempotencyKey(
                                "inbound:after-racing-return"
                            ),
                        )
                        assert isinstance(sent, Success), sent
                        after = await wait_for_context_state(
                            host,
                            context_id=context_id,
                            predicate=lambda state: len(state.runs) >= 2
                            and state.runs[-1].phase is RunPhase.SUCCEEDED,
                            what="the real message's execution to return",
                        )
                        assert len(after.runs) == 2
                        assert any(
                            item.source_message_id == sent.unwrap().message_id
                            and item.assigned_run_id == after.runs[1].invocation.run_id
                            for item in after.conversation_inputs
                        )
                        assert inference.request_count == 3
                        assert inference.exhausted_requests == 0
                        assert await _mailbox_readiness(store_root, context_id) == (
                            operation_id,
                        )
            finally:
                inference.release_return.set()


@pytest.mark.anyio
async def test_readiness_during_a_suspending_step_wakes_once_after_it_ends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _HeldOrigin() as download:
        start = _start_unread_download(download.url)
        suspending = execute_python_turn("Wait for the transfer.", "await suspend()\n")
        with _HeldReturnInference((start, suspending, _RETURN)) as inference:
            await configure_local_provider(store_root, inference.port, monkeypatch)
            app = create_test_http_app(store_root)
            try:
                async with app.router.lifespan_context(app):
                    async with Client.connect(
                        "http://perdura.test",
                        transport=httpx.ASGITransport(app=app),
                        token=http_app_token(app),
                    ) as client:
                        host = host_server_state(app)
                        created = await create_agent_context(
                            client,
                            "suspend while an earlier download becomes ready",
                        )
                        context_id = str(created.context_id)
                        assert await anyio.to_thread.run_sync(
                            inference.return_requested.wait,
                            RUNTIME_OBSERVATION_BUDGET_SECONDS,
                        )
                        download.release.set()
                        landed = await wait_for_context_state(
                            host,
                            context_id=context_id,
                            predicate=lambda state: bool(_readiness_ids(state)),
                            what="readiness while the suspending Step is held",
                        )
                        held_step = landed.steps[-1]
                        assert held_step.terminal is None
                        assert len(landed.runs) == 1
                        assert inference.request_count == 2
                        readiness = _readiness_ids(landed)
                        assert len(readiness) == 1
                        inference.release_return.set()
                        returned = await wait_for_context_state(
                            host,
                            context_id=context_id,
                            predicate=lambda state: state.record.lifecycle
                            is ContextLifecycle.CLOSED,
                            what="one readiness wake after the suspending Step ends",
                        )
                        assert len(returned.runs) == 2
                        assert returned.runs[0].phase is RunPhase.WAITING
                        assert returned.runs[1].phase is RunPhase.SUCCEEDED
                        assert (
                            str(returned.runs[1].invocation.wake_message_id)
                            == readiness[0]
                        )
                        assert returned.step(held_step.step_id).terminal is not None
                        assert inference.request_count == 3
                        assert inference.exhausted_requests == 0
            finally:
                inference.release_return.set()
