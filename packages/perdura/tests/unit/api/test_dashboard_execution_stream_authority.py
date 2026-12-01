"""Dashboard-only read evidence preserves canonical execution stream semantics."""

import json
from pathlib import Path

import anyio
import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.context_stream_reads import ContextStreamReads
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.api.http.dashboard.event_transport import router as transport_router
from perdura.api.http.dashboard.run_events import router as dashboard_router
from perdura.api.http.deps import get_application_services
from perdura.api.http.streaming import LiveStreamLifetime
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.contracts.dashboard.runs import DashboardRunExecutionEvent
from perdura.contracts.execution_events import (
    RunEventKind,
    RunExecutionEvent,
    RunStepTextOutput,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.context.messages import RUN_ADMITTED, RunAdmitted
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.execution_identity import (
    derive_run_idle_message_id,
    derive_step_terminal_message_id,
)
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    CancellationReason,
    ErrorCategory,
    StepError,
    StepExecutionEvidence,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.messaging.message_log import MessageLogClosed
from perdura.kernel.run.commands import RunContinue, RunFail, RunReturn, RunWait
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_IDLE,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    RunChanged,
    RunIdle,
    RunStarted,
    StepExitRecorded,
)
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.reducer import project_step_exit_phase
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
)
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT
from pydantic import ValidationError
from starlette.types import Message as AsgiMessage
from starlette.types import Receive, Scope, Send


class _FiniteReads(ContextStreamReads):
    def __init__(self, *, closing="subscription"):
        super().__init__()
        self.closing = closing

    async def read_after(self, context_id, position, *, limit):
        page = await super().read_after(context_id, position, limit=limit)
        if not page:
            if self.closing == "log":
                raise MessageLogClosed(
                    location="SQLiteMessageLog.read_after",
                    path=Path("context/domain.db"),
                    scope=MessageScope.CONTEXT,
                )
            await self.local.aclose()
        return page


def _boundary(runtime):
    class Services:
        channels = ChannelUseCases(runtime)

    app = FastAPI()
    app.state.live_stream_lifetime = LiveStreamLifetime()
    app.include_router(dashboard_router)
    app.include_router(transport_router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def operator(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    return app


@pytest.mark.parametrize("closing", ["subscription", "log"])
async def test_dashboard_stream_source_closure_ends_normally(closing):
    runtime = _FiniteReads(closing=closing)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert events == [] and payloads == []
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


class _WireCapture:
    def __init__(self, app):
        self.app = app
        self.bodies: list[bytes] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def capture(message: AsgiMessage) -> None:
            if message["type"] == "http.response.body":
                self.bodies.append(message.get("body", b""))
            await send(message)

        await self.app(scope, receive, capture)

    def payloads(self):
        return [
            json.loads(line.removeprefix("data: "))
            for line in b"".join(self.bodies).decode().splitlines()
            if line.startswith("data: ")
        ]


class _BackpressuredWireCapture(_WireCapture):
    def __init__(self, app):
        super().__init__(app)
        self.first_body_started = anyio.Event()
        self.release_first_body = anyio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def capture(message: AsgiMessage) -> None:
            if message["type"] == "http.response.body":
                body = message.get("body", b"")
                self.bodies.append(body)
                if body and not self.first_body_started.is_set():
                    self.first_body_started.set()
                    await self.release_first_body.wait()
            await send(message)

        await self.app(scope, receive, capture)


def _run_cursor(position: int) -> str:
    return encode_message_log_cursor(
        LogPosition(position), context_id=LONG_CONTEXT_ID, run_id=RunId("run-0")
    )


def _fact(name, payload, *, identity="phase-event", caused_by=None):
    return Message(
        meta=MessageMeta(
            id=MessageId(identity),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.public-run-stream"),
            ),
            at=OccurredAt(10000),
            caused_by=caused_by,
        ),
        data=payload,
    )


async def _dashboard_events(runtime, *, cursor=None):
    wire = _WireCapture(_boundary(runtime))
    if cursor is None:
        cursor = encode_message_log_cursor(
            LogPosition(0), context_id=LONG_CONTEXT_ID, run_id=RunId("run-0")
        )
    async with httpx.AsyncClient(
        headers={"X-Request-ID": "dashboard-stream"},
        base_url="http://native.test",
        transport=httpx.ASGITransport(app=wire),
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-0/execution/events",
            params={"after_cursor": cursor},
        )
    assert response.status_code == 200, response.text
    payloads = wire.payloads()
    events = [
        DashboardRunExecutionEvent.model_validate(payload) for payload in payloads
    ]
    assert [event.model_dump(mode="json") for event in events] == payloads
    assert runtime.subscriptions[0].closed
    return events, payloads


async def test_dashboard_phase_without_a_causing_fact_never_names_a_later_step():
    runtime = _FiniteReads()
    run = runtime.fixture.state.run(RunId("run-0"))
    message = _fact(RUN_STARTED, RunStarted(run_id=run.invocation.run_id))
    runtime.messages = ((LogPosition(1), SchemaVersion(1), message),)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert len(events) == 1
        assert payloads[0]["kind"] == "phase_changed"
        assert payloads[0]["step_id"] is None
        assert events[0].step_id is None
        assert events[0].step_text_output is None
    finally:
        await runtime.close()


def _recorded_phase(phase, evidence):
    runtime = _FiniteReads()
    state = runtime.fixture.state
    original = next(step for step in state.steps if step.execution is not None)
    assert original.execution is not None
    output = StepTextOutput(
        display='causing "quoted"\nnext line λ',
        total_characters=len('causing "quoted"\nnext line λ'),
    )
    if evidence == "truncated":
        display = "bounded prefix\n" + "x" * (
            OBSERVATION_TEXT_CHAR_LIMIT - len("bounded prefix\n")
        )
        output = StepTextOutput(
            display=display,
            total_characters=OBSERVATION_TEXT_CHAR_LIMIT + 57,
            body_ref=python_value_ref("public-sse-private-body"),
        )
    elif evidence == "empty":
        output = StepTextOutput()
    execution = (
        None
        if evidence == "absent"
        else original.execution.model_copy(update={"text_output": output})
    )
    result = python_value_ref("public-sse-return")
    terminal = StepTerminal(
        kind=StepTerminalKind.COMPLETED,
        output=StepOutput(value=result if phase is RunPhase.SUCCEEDED else None),
        error=None,
    )
    if phase is RunPhase.CANCELLED:
        terminal = StepTerminal(
            kind=StepTerminalKind.CANCELLED,
            output=None,
            error=None,
            cancellation_reason=CancellationReason.USER_REQUESTED,
            cancellation_mode=CancellationMode.HARD,
            cancellation_mode_origin=CancellationModeOrigin.REQUESTED,
        )
    elif phase is RunPhase.FAILED:
        terminal = StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            error=StepError(
                category=ErrorCategory.UNKNOWN,
                developer=DeveloperDiagnostic(summary="Recorded failure"),
                agent_sentence="Recorded failure",
                location="fixture",
            ),
            failure_origin=StepFailureOrigin.LIVE,
        )
    elif phase is RunPhase.PAUSING:
        terminal = StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Runtime interrupted"),
                agent_sentence="Runtime interrupted",
                location="fixture",
            ),
            failure_origin=StepFailureOrigin.RUNTIME_INTERRUPTED,
            interruption=StepInterruptionEvidence(
                recovered_by=RuntimeComponentId("public-sse-fixture"),
                execution=StepExecutionEvidence(
                    code_began=True, outcome_unknown_operation_ids=()
                ),
                inbox_disposition=InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN,
            ),
        )
    if execution is not None:
        execution = execution.model_copy(update={"execution_result": terminal.output})
    step = StepProjection.model_validate(
        {
            **original.model_dump(mode="python"),
            "execution": execution,
            "terminal": terminal,
        }
    )
    state = ContextState.model_validate(
        {
            **state.model_dump(mode="python"),
            "steps": tuple(
                step if item.step_id == step.step_id else item for item in state.steps
            ),
        }
    )
    runtime.fixture = LongContext(state=state, log=runtime.fixture.log)
    if phase is RunPhase.QUEUED:
        queued = state.run(step.run_id).model_copy(
            update={"phase": phase, "step_ids": (), "attempt": None, "started_at": None}
        )
        message = _fact(RUN_ADMITTED, RunAdmitted(run=queued), identity="admitted")
        expected_events = 1
    elif phase is RunPhase.CANCELLING:
        message = _fact(
            RUN_CANCEL_REQUESTED,
            RunStarted(run_id=step.run_id)
            if phase is RunPhase.RUNNING
            else RunChanged(
                run=state.run(step.run_id).model_copy(update={"phase": phase})
            ),
            identity="cancelling",
        )
        expected_events = 1
    else:
        run = state.run(step.run_id).model_copy(
            update={
                "phase": RunPhase.RUNNING,
                "pause_requested": False,
                "settled_at": None,
            }
        )
        if phase is RunPhase.SUCCEEDED:
            transition = RunReturn(value=result)
        elif phase is RunPhase.FAILED:
            transition = RunFail(
                error=RunFailure(
                    category=ErrorCategory.UNKNOWN,
                    developer=DeveloperDiagnostic(summary="Recorded failure"),
                    agent_sentence="Recorded failure",
                    exit_code=1,
                ),
                origin=RunFailureClaimOrigin.AGENT_CLAIMED,
            )
        elif phase is RunPhase.WAITING:
            transition = RunWait(
                message_ids=step.inbox_message_ids,
                reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED),
            )
        else:
            transition = RunContinue()
        if phase in {RunPhase.PAUSING, RunPhase.PAUSED}:
            run = run.model_copy(
                update={
                    "phase": RunPhase.PAUSING,
                    "pause_requested": True,
                }
            )
        projected_phase = project_step_exit_phase(run, step.mode, terminal, transition)
        assert projected_phase is phase
        message = _fact(
            STEP_EXIT_RECORDED,
            StepExitRecorded(
                context_id=LONG_CONTEXT_ID,
                run_id=step.run_id,
                step_id=step.step_id,
                attempt=step.attempt,
                terminal=terminal,
                execution=execution,
                transition=transition,
                phase=projected_phase,
            ),
            identity=str(step.terminal_message_id),
        )
        expected_events = 2
    runtime.messages = ((LogPosition(1), SchemaVersion(1), message),)
    return runtime, step, output, expected_events, message


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query_position", "header_position"),
    [(None, 0), (0, 1)],
    ids=["last-event-id", "query-takes-precedence"],
)
async def test_dashboard_run_http_resume_uses_last_event_id_before_the_log_head(
    query_position, header_position
):
    runtime, _, _, expected_events, _ = _recorded_phase(RunPhase.SUCCEEDED, "present")
    wire = _WireCapture(_boundary(runtime))
    query = (
        {} if query_position is None else {"after_cursor": _run_cursor(query_position)}
    )
    try:
        async with httpx.AsyncClient(
            base_url="http://native.test", transport=httpx.ASGITransport(app=wire)
        ) as client:
            response = await client.get(
                f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-0/execution/events",
                params=query,
                headers={
                    "Last-Event-ID": _run_cursor(header_position),
                    "X-Request-ID": "public-run-resume",
                },
            )

        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        assert len(wire.payloads()) == expected_events
        assert runtime.history_reads[0] == LogPosition(0)
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


@pytest.mark.anyio
async def test_dashboard_run_http_refuses_an_unissued_last_event_id_before_subscribing():
    runtime = _FiniteReads()
    wire = _WireCapture(_boundary(runtime))
    try:
        async with httpx.AsyncClient(
            base_url="http://native.test", transport=httpx.ASGITransport(app=wire)
        ) as client:
            response = await client.get(
                f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-0/execution/events",
                headers={
                    "Last-Event-ID": "not-a-host-issued-cursor",
                    "X-Request-ID": "public-run-invalid-resume",
                },
            )

        assert response.status_code == 400, response.text
        assert runtime.subscriptions == []
        assert runtime.history_reads == []
    finally:
        await runtime.close()


@pytest.mark.anyio
async def test_dashboard_stream_waits_for_a_slow_consumer_and_closes_after_delivery():
    runtime, _, _, expected_events, _ = _recorded_phase(RunPhase.SUCCEEDED, "present")
    wire = _BackpressuredWireCapture(_boundary(runtime))
    responses = []
    finished = anyio.Event()
    try:
        async with httpx.AsyncClient(
            headers={"X-Request-ID": "dashboard-stream"},
            base_url="http://native.test",
            transport=httpx.ASGITransport(app=wire),
        ) as client:
            async with anyio.create_task_group() as tasks:

                async def open_stream():
                    responses.append(
                        await client.get(
                            f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-0/execution/events",
                            params={"after_cursor": _run_cursor(0)},
                        )
                    )
                    finished.set()

                tasks.start_soon(open_stream)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await wire.first_body_started.wait()
                assert len(wire.payloads()) == 1
                assert not runtime.subscriptions[0].closed
                wire.release_first_body.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await finished.wait()
                tasks.cancel_scope.cancel()
        assert len(responses) == 1
        assert responses[0].status_code == 200
        payloads = wire.payloads()
        assert len(payloads) == expected_events
        assert [payload["kind"] for payload in payloads] == [
            "step_settled",
            "phase_changed",
        ]
        assert runtime.subscriptions[0].closed
    finally:
        wire.release_first_body.set()
        await runtime.close()


@pytest.mark.parametrize("phase", list(RunPhase), ids=lambda phase: phase.value)
@pytest.mark.parametrize("evidence", ["present", "absent", "empty", "truncated"])
async def test_dashboard_phase_text_survives_actual_sse_json_and_dto(phase, evidence):
    runtime, step, output, expected_events, message = _recorded_phase(phase, evidence)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert len(events) == expected_events
        payload = payloads[-1]
        event = events[-1]
        assert payload["kind"] == "phase_changed"
        assert payload["phase"] == phase.value
        assert (
            payload["context_id"],
            payload["run_id"],
            payload["source_message_id"],
        ) == (str(LONG_CONTEXT_ID), str(step.run_id), str(message.meta.id))
        assert event.phase.value == phase.value
        expected = None
        if phase in {
            RunPhase.WAITING,
            RunPhase.SUCCEEDED,
            RunPhase.FAILED,
            RunPhase.CANCELLED,
        } and evidence in {"present", "truncated"}:
            expected = {
                "text": output.display,
                "total_characters": output.total_characters,
                "omitted_characters": output.omitted_characters,
            }
        assert payload["step_text_output"] == expected
        assert (
            None
            if event.step_text_output is None
            else event.step_text_output.model_dump(mode="json")
        ) == expected
        assert payload["step_id"] == (
            None if expected_events == 1 else str(step.step_id)
        )
        assert payload["cursor"] == encode_message_log_cursor(
            LogPosition(1),
            context_id=LONG_CONTEXT_ID,
            run_id=step.run_id,
            event_index=expected_events - 1,
        )
        if expected_events == 2:
            assert payloads[0]["kind"] == "step_settled"
            assert payloads[0]["step_id"] == str(step.step_id)
            assert payloads[0]["step_seq"] == step.seq
            assert payloads[0]["inbox_message_ids"] == list(step.inbox_message_ids)
            assert payloads[0]["phase"] is None
            assert payloads[0]["step_text_output"] is None
            assert payloads[0]["cursor"] == encode_message_log_cursor(
                LogPosition(1),
                context_id=LONG_CONTEXT_ID,
                run_id=step.run_id,
                event_index=0,
            )
        if expected is not None:
            assert set(payload["step_text_output"]) == {
                "text",
                "total_characters",
                "omitted_characters",
            }
    finally:
        await runtime.close()


@pytest.mark.parametrize("error_type", [ContextAccessDenied, RuntimeError])
async def test_dashboard_sdk_stream_does_not_swallow_revocation_or_unknown_failure(
    error_type,
):
    error = error_type("Read authority failed")

    class FailingReads(_FiniteReads):
        async def read_after(self, context_id, position, *, limit):
            raise error

    runtime = FailingReads()
    try:
        with pytest.raises(error_type) as failed:
            await _dashboard_events(runtime)
        assert failed.value is error
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


async def test_dashboard_request_cancellation_closes_the_run_subscription():
    waiting = anyio.Event()
    cancelled = anyio.Event()

    class WaitingReads(ContextStreamReads):
        async def read_after(self, context_id, position, *, limit):
            waiting.set()
            return ()

    runtime = WaitingReads()

    async def read():
        try:
            await _dashboard_events(runtime)
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            raise

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(read)
            await waiting.wait()
            tasks.cancel_scope.cancel()
        assert cancelled.is_set()
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


@pytest.mark.parametrize("evidence", ["present", "truncated"])
@pytest.mark.parametrize("event_index", [0, 1])
async def test_dashboard_sdk_reconnect_resumes_inside_one_step_exit_batch(
    evidence, event_index
):
    runtime, step, output, _, _ = _recorded_phase(RunPhase.SUCCEEDED, evidence)
    cursor = encode_message_log_cursor(
        LogPosition(1),
        context_id=LONG_CONTEXT_ID,
        run_id=step.run_id,
        event_index=event_index,
    )
    try:
        events, payloads = await _dashboard_events(runtime, cursor=cursor)
        if event_index == 1:
            assert events == []
            assert payloads == []
        else:
            assert len(events) == 1
            payload = payloads[0]
            assert payload["kind"] == "phase_changed"
            assert payload["step_text_output"] == {
                "text": output.display,
                "total_characters": output.total_characters,
                "omitted_characters": output.omitted_characters,
            }
            assert payload["cursor"] == encode_message_log_cursor(
                LogPosition(1),
                context_id=LONG_CONTEXT_ID,
                run_id=step.run_id,
                event_index=1,
            )
        assert runtime.history_reads[0] == LogPosition(0)
    finally:
        await runtime.close()


async def test_dashboard_sdk_ignores_foreign_fact_with_colliding_run_and_step_ids():
    runtime, step, output, _, owned = _recorded_phase(RunPhase.SUCCEEDED, "present")
    assert isinstance(owned.data, StepExitRecorded)
    foreign_context = _fact(
        STEP_EXIT_RECORDED,
        owned.data.model_copy(
            update={"context_id": ContextId("foreign"), "execution": None}
        ),
        identity="foreign-context-exit",
    )
    foreign_run = _fact(
        STEP_EXIT_RECORDED,
        owned.data.model_copy(update={"run_id": RunId("foreign"), "execution": None}),
        identity="foreign-run-exit",
    )
    runtime.messages = (
        (LogPosition(1), SchemaVersion(1), foreign_context),
        (LogPosition(2), SchemaVersion(1), foreign_run),
        (LogPosition(3), SchemaVersion(1), owned),
    )
    try:
        events, payloads = await _dashboard_events(runtime)
        assert len(events) == 2
        assert [payload["source_message_id"] for payload in payloads] == [
            str(owned.meta.id),
            str(owned.meta.id),
        ]
        assert payloads[-1]["step_id"] == str(step.step_id)
        assert payloads[-1]["step_text_output"]["text"] == output.display
        assert payloads[-1]["cursor"] == encode_message_log_cursor(
            LogPosition(3),
            context_id=LONG_CONTEXT_ID,
            run_id=step.run_id,
            event_index=1,
        )
    finally:
        await runtime.close()


@pytest.mark.parametrize("foreign", ["context", "run"])
async def test_dashboard_stream_refuses_another_owners_cursor(foreign):
    runtime = _FiniteReads()
    cursor = encode_message_log_cursor(
        LogPosition(0),
        context_id=ContextId("foreign") if foreign == "context" else LONG_CONTEXT_ID,
        run_id=RunId("foreign") if foreign == "run" else RunId("run-0"),
    )
    wire = _WireCapture(_boundary(runtime))
    try:
        async with httpx.AsyncClient(
            headers={"X-Request-ID": "dashboard-stream"},
            base_url="http://native.test",
            transport=httpx.ASGITransport(app=wire),
        ) as client:
            result = await client.get(
                f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-0/execution/events",
                params={"after_cursor": cursor},
            )
        assert result.status_code == 400, result.text
        problem = json.loads(b"".join(wire.bodies))
        assert problem["detail"]["code"] == "validation"
        assert runtime.subscriptions == []
        assert runtime.history_reads == []
    finally:
        await runtime.close()


@pytest.mark.parametrize("cause", ["terminal", "started", "unrelated"])
async def test_dashboard_run_changed_uses_only_its_exact_recorded_causing_step(cause):
    runtime, step, output, _, _ = _recorded_phase(RunPhase.FAILED, "present")
    caused_by = (
        step.terminal_message_id
        if cause == "terminal"
        else (
            step.started_message_id
            if cause == "started"
            else MessageId("unknown-cause")
        )
    )
    run = runtime.fixture.state.run(step.run_id).model_copy(
        update={
            "phase": RunPhase.FAILED,
            "error": RunFailure(
                category=ErrorCategory.UNKNOWN,
                developer=DeveloperDiagnostic(summary="Recorded failure"),
                agent_sentence="Recorded failure",
                exit_code=1,
            ),
        }
    )
    message = _fact(
        RUN_FAILED, RunChanged(run=run), identity="run-failed", caused_by=caused_by
    )
    runtime.messages = ((LogPosition(1), SchemaVersion(1), message),)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert len(events) == 1
        payload = payloads[0]
        if cause == "unrelated":
            assert payload["step_id"] is None
            assert payload["step_text_output"] is None
        else:
            assert payload["step_id"] == str(step.step_id)
            assert payload["step_text_output"] == {
                "text": output.display,
                "total_characters": output.total_characters,
                "omitted_characters": output.omitted_characters,
            }
        assert payload["source_message_id"] == str(message.meta.id)
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "phase",
    [RunPhase.RUNNING, RunPhase.CANCELLING, RunPhase.PAUSING],
)
async def test_dashboard_nonending_phase_suppresses_a_matching_steps_recorded_text(
    phase,
):
    runtime, step, output, _, _ = _recorded_phase(RunPhase.FAILED, "present")
    assert output.display
    run = runtime.fixture.state.run(step.run_id).model_copy(
        update={
            "phase": phase,
            "pause_requested": phase is RunPhase.PAUSING,
            "cancellation_reason": CancellationReason.USER_REQUESTED
            if phase is RunPhase.CANCELLING
            else None,
        }
    )
    message_name = {
        RunPhase.RUNNING: RUN_STARTED,
        RunPhase.CANCELLING: RUN_CANCEL_REQUESTED,
        RunPhase.PAUSING: RUN_PAUSE_REQUESTED,
    }[phase]
    message = _fact(
        message_name,
        RunStarted(run_id=run.invocation.run_id)
        if phase is RunPhase.RUNNING
        else RunChanged(run=run),
        identity=f"known-step-{phase.value}",
        caused_by=step.terminal_message_id,
    )
    runtime.messages = ((LogPosition(1), SchemaVersion(1), message),)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert len(events) == 1
        assert payloads[0]["phase"] == phase.value
        assert payloads[0]["step_id"] == str(step.step_id)
        assert payloads[0]["step_text_output"] is None
        assert payloads[0]["wait_reason"] is None
    finally:
        await runtime.close()


@pytest.mark.parametrize("source", ["run-changed", "step-exit"])
async def test_dashboard_failure_reason_retains_a_summary_longer_than_512(source):
    runtime, step, _, _, original = _recorded_phase(RunPhase.FAILED, "present")
    summary = "x" * 600
    failure = RunFailure(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=summary,
        exit_code=1,
    )
    if source == "run-changed":
        run = runtime.fixture.state.run(step.run_id).model_copy(
            update={"phase": RunPhase.FAILED, "error": failure}
        )
        message = _fact(
            RUN_FAILED,
            RunChanged(run=run),
            identity="long-failure",
            caused_by=step.terminal_message_id,
        )
    else:
        assert isinstance(original.data, StepExitRecorded)
        message = original.model_copy(
            update={
                "data": original.data.model_copy(
                    update={
                        "transition": RunFail(
                            error=failure, origin=RunFailureClaimOrigin.AGENT_CLAIMED
                        )
                    }
                )
            }
        )
    runtime.messages = ((LogPosition(1), SchemaVersion(1), message),)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert payloads[-1]["phase"] == "failed"
        assert payloads[-1].get("reason") == summary
        assert events[-1].model_dump(mode="json").get("reason") == summary
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "kind,expected",
    [
        (RunWaitReasonKind.REQUESTED, "requested"),
        (
            RunWaitReasonKind.REQUESTED_SIGNAL_SWALLOWED,
            "requested_signal_swallowed",
        ),
    ],
)
async def test_dashboard_waiting_reason_preserves_machine_kind(kind, expected):
    runtime, step, _, _, original = _recorded_phase(RunPhase.WAITING, "present")
    assert isinstance(original.data, StepExitRecorded)
    reason = RunWaitReason(kind=kind)
    message = original.model_copy(
        update={
            "data": original.data.model_copy(
                update={
                    "transition": RunWait(
                        message_ids=step.inbox_message_ids, reason=reason
                    )
                }
            )
        }
    )
    runtime.messages = ((LogPosition(1), SchemaVersion(1), message),)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert payloads[-1]["wait_reason"]["kind"] == kind.value
        assert payloads[-1].get("reason") == expected
        assert events[-1].wait_reason.kind.value == kind.value
        assert events[-1].model_dump(mode="json").get("reason") == expected
    finally:
        await runtime.close()


async def test_actual_public_waiting_projection_refuses_a_missing_machine_reason():
    runtime, _, _, _, original = _recorded_phase(RunPhase.WAITING, "present")
    assert isinstance(original.data, StepExitRecorded)
    message = original.model_copy(
        update={
            "data": original.data.model_copy(
                update={"transition": RunWait(message_ids=(), reason=None)}
            )
        }
    )
    runtime.messages = ((LogPosition(1), SchemaVersion(1), message),)
    try:
        with pytest.raises(ValidationError):
            await _dashboard_events(runtime)
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "phase",
    [
        RunPhase.QUEUED,
        RunPhase.RUNNING,
        RunPhase.PAUSING,
        RunPhase.PAUSED,
        RunPhase.CANCELLING,
    ],
)
def test_dashboard_dto_refuses_text_outside_turn_ending_phases(phase):
    with pytest.raises(ValidationError):
        RunExecutionEvent(
            kind=RunEventKind.PHASE_CHANGED,
            context_id=LONG_CONTEXT_ID,
            run_id=RunId("run-0"),
            cursor="source",
            phase=phase,
            step_text_output=RunStepTextOutput(
                text="hi", total_characters=2, omitted_characters=0
            ),
        )


@pytest.mark.parametrize(
    "phase", [phase for phase in RunPhase if phase is not RunPhase.WAITING]
)
def test_dashboard_dto_refuses_wait_reason_outside_waiting(phase):
    with pytest.raises(ValidationError):
        RunExecutionEvent(
            kind=RunEventKind.PHASE_CHANGED,
            context_id=LONG_CONTEXT_ID,
            run_id=RunId("run-0"),
            cursor="source",
            phase=phase,
            wait_reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED),
        )


@pytest.mark.parametrize(
    "kind",
    [RunEventKind.KEEPALIVE, RunEventKind.STEP_STARTED, RunEventKind.STEP_SETTLED],
)
def test_dashboard_dto_refuses_phase_metadata_on_nonphase_kinds(kind):
    with pytest.raises(ValidationError):
        RunExecutionEvent(
            kind=kind,
            context_id=LONG_CONTEXT_ID,
            run_id=RunId("run-0"),
            cursor="source",
            phase=RunPhase.SUCCEEDED,
        )


def test_dashboard_phase_dto_requires_phase_and_waiting_machine_reason():
    with pytest.raises(ValidationError):
        RunExecutionEvent(
            kind=RunEventKind.PHASE_CHANGED,
            context_id=LONG_CONTEXT_ID,
            run_id=RunId("run-0"),
            cursor="source",
        )
    with pytest.raises(ValidationError):
        RunExecutionEvent(
            kind=RunEventKind.PHASE_CHANGED,
            context_id=LONG_CONTEXT_ID,
            run_id=RunId("run-0"),
            cursor="source",
            phase=RunPhase.WAITING,
        )


def _recorded_idle(reason):
    runtime, step, _, _, _ = _recorded_phase(RunPhase.WAITING, "present")
    if reason in {RunIdleReason.PAUSED, RunIdleReason.COMPLETED}:
        state = runtime.fixture.state
        active = state.active_step(step.run_id)
        assert active is not None
        value = python_value_ref("idle-return")
        terminal_id = derive_step_terminal_message_id(active.started_message_id)
        step = StepProjection.model_validate(
            {
                **active.model_dump(mode="python"),
                "terminal": StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=value),
                    error=None,
                ),
                "terminal_message_id": terminal_id,
                "terminal_at": OccurredAt(10000),
            }
        )
        run = state.run(step.run_id).model_copy(
            update={
                "phase": (
                    RunPhase.PAUSED
                    if reason is RunIdleReason.PAUSED
                    else RunPhase.SUCCEEDED
                ),
                "settled_at": (
                    None if reason is RunIdleReason.PAUSED else OccurredAt(10000)
                ),
                "transition_message_id": terminal_id,
                "transitioned_at": OccurredAt(10000),
            }
        )
        state = ContextState.model_validate(
            {
                **state.model_dump(mode="python"),
                "runs": tuple(
                    run if item.invocation.run_id == step.run_id else item
                    for item in state.runs
                ),
                "steps": tuple(
                    step if item.step_id == step.step_id else item
                    for item in state.steps
                ),
            }
        )
        runtime.fixture = LongContext(state=state, log=runtime.fixture.log)
    assert step.terminal_message_id is not None
    idle = _fact(
        RUN_IDLE,
        RunIdle(
            context_id=LONG_CONTEXT_ID,
            run_id=step.run_id,
            step_id=step.step_id,
            reason=reason,
        ),
        identity=str(derive_run_idle_message_id(step.terminal_message_id)),
        caused_by=step.terminal_message_id,
    )
    runtime.messages = ((LogPosition(1), SchemaVersion(1), idle),)
    return runtime, step, idle


@pytest.mark.parametrize("reason", list(RunIdleReason))
async def test_recorded_idle_checkpoint_survives_dashboard_http_json(reason):
    runtime, step, idle = _recorded_idle(reason)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert len(events) == 1
        payload = payloads[0]
        assert payload["kind"] == "idle"
        assert payload["idle_reason"] == reason.value
        assert payload["context_id"] == str(LONG_CONTEXT_ID)
        assert payload["run_id"] == str(step.run_id)
        assert payload["step_id"] == str(step.step_id)
        assert payload["source_message_id"] == str(idle.meta.id)
        assert payload["cursor"] == encode_message_log_cursor(
            LogPosition(1),
            context_id=LONG_CONTEXT_ID,
            run_id=step.run_id,
            event_index=0,
        )
        assert payload["phase"] is None
        assert payload["reason"] is None
        assert payload["wait_reason"] is None
        assert payload["step_text_output"] is None
        if reason is RunIdleReason.WAITING:
            # A committed checkpoint remains history after the Run resumes.
            assert runtime.fixture.state.run(step.run_id).phase is RunPhase.RUNNING
        elif reason is RunIdleReason.PAUSED:
            assert runtime.fixture.state.run(step.run_id).phase is RunPhase.PAUSED
        else:
            assert runtime.fixture.state.run(step.run_id).phase is RunPhase.SUCCEEDED
    finally:
        await runtime.close()


@pytest.mark.parametrize("reason", list(RunIdleReason))
async def test_dashboard_serializes_the_recorded_idle_checkpoint_with_its_own_dto(
    reason,
):
    runtime, step, idle = _recorded_idle(reason)
    wire = _WireCapture(_boundary(runtime))
    try:
        async with httpx.AsyncClient(
            base_url="http://native.test", transport=httpx.ASGITransport(app=wire)
        ) as client:
            response = await client.get(
                f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/{step.run_id}/execution/events",
                params={
                    "after_cursor": encode_message_log_cursor(
                        LogPosition(0), context_id=LONG_CONTEXT_ID, run_id=step.run_id
                    )
                },
                headers={"X-Request-ID": "dashboard-idle-checkpoint"},
            )
        assert response.status_code == 200
        (payload,) = wire.payloads()
        view = DashboardRunExecutionEvent.model_validate(payload)
        assert view.model_dump(mode="json") == payload
        assert payload["kind"] == "idle"
        assert payload["idle_reason"] == reason.value
        assert payload["step_id"] == str(step.step_id)
        assert payload["source_message_id"] == str(idle.meta.id)
        assert payload["phase"] is None and payload["reason"] is None
        assert payload["step_text_output"] is None and payload["wait_reason"] is None
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


@pytest.mark.parametrize("foreign", ["context", "run"])
async def test_dashboard_idle_never_borrows_a_foreign_owners_colliding_step(foreign):
    runtime, _, owned = _recorded_idle(RunIdleReason.WAITING)
    assert isinstance(owned.data, RunIdle)
    wrong = owned.model_copy(
        update={
            "data": owned.data.model_copy(
                update={
                    "context_id": ContextId("another-context")
                    if foreign == "context"
                    else LONG_CONTEXT_ID,
                    "run_id": RunId("another-run")
                    if foreign == "run"
                    else owned.data.run_id,
                }
            )
        }
    )
    runtime.messages = ((LogPosition(1), SchemaVersion(1), wrong),)
    try:
        events, payloads = await _dashboard_events(runtime)
        assert events == [] and payloads == []
    finally:
        await runtime.close()


@pytest.mark.parametrize("reason", list(RunIdleReason))
async def test_dashboard_sdk_resumes_after_an_idle_fact_without_reemitting_it(reason):
    runtime, step, _ = _recorded_idle(reason)
    try:
        events, payloads = await _dashboard_events(
            runtime,
            cursor=encode_message_log_cursor(
                LogPosition(1),
                context_id=LONG_CONTEXT_ID,
                run_id=step.run_id,
                event_index=0,
            ),
        )
        assert events == [] and payloads == []
    finally:
        await runtime.close()


@pytest.mark.parametrize("missing", ["step_id", "idle_reason"])
def test_dashboard_idle_requires_its_recorded_step_and_closed_reason(missing):
    fields = {
        "kind": RunEventKind.IDLE,
        "context_id": LONG_CONTEXT_ID,
        "run_id": RunId("run-0"),
        "cursor": "source",
        "step_id": "recorded-step",
        "idle_reason": RunIdleReason.WAITING,
    }
    fields.pop(missing)
    with pytest.raises(ValidationError):
        RunExecutionEvent.model_validate(fields)


@pytest.mark.parametrize(
    "kind", [kind for kind in RunEventKind if kind is not RunEventKind.IDLE]
)
def test_dashboard_nonidle_event_refuses_an_idle_reason(kind):
    with pytest.raises(ValidationError):
        RunExecutionEvent(
            kind=kind,
            context_id=LONG_CONTEXT_ID,
            run_id=RunId("run-0"),
            cursor="source",
            phase=RunPhase.SUCCEEDED if kind is RunEventKind.PHASE_CHANGED else None,
            idle_reason=RunIdleReason.COMPLETED,
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("phase", RunPhase.SUCCEEDED),
        ("reason", "completed"),
        ("wait_reason", {"kind": "requested"}),
        (
            "step_text_output",
            {"text": "unrelated", "total_characters": 9, "omitted_characters": 0},
        ),
        ("idle_reason", "busy"),
    ],
)
def test_dashboard_idle_refuses_phase_metadata_or_an_open_reason(field, value):
    fields = {
        "kind": "idle",
        "context_id": str(LONG_CONTEXT_ID),
        "run_id": "run-0",
        "cursor": "source",
        "step_id": "recorded-step",
        "idle_reason": "waiting",
    }
    fields[field] = value
    with pytest.raises(ValidationError):
        RunExecutionEvent.model_validate(fields)


def test_run_wait_vocabulary_contains_only_current_parking_reasons() -> None:
    retired = {"turn_ended", "legacy_unspecified"}
    previous = {
        "requested",
        "requested_signal_swallowed",
        "approval_pending",
        *retired,
    }
    assert {kind.value for kind in RunWaitReasonKind} == previous - retired


@pytest.mark.anyio
@pytest.mark.parametrize("body_resume", [False, True])
async def test_multiplex_transport_resumes_the_exact_resource_and_isolates_refusal(
    body_resume,
):
    runtime, _, _, expected_events, _ = _recorded_phase(RunPhase.SUCCEEDED, "present")
    url = f"/ui-api/v1/contexts/{LONG_CONTEXT_ID}/runs/run-0/execution/events"
    requested = {"url": url}
    if body_resume:
        requested["after_cursor"] = _run_cursor(0)
    wire = _WireCapture(_boundary(runtime))
    try:
        async with httpx.AsyncClient(
            base_url="http://native.test", transport=httpx.ASGITransport(app=wire)
        ) as client:
            response = await client.post(
                "/ui-api/v1/events/stream",
                json={
                    "subscriptions": [
                        {"url": "/ui-api/v1/unknown/events"},
                        requested,
                    ]
                },
                headers={
                    "Last-Event-ID": json.dumps(
                        {
                            "url": url,
                            "after_cursor": _run_cursor(1 if body_resume else 0),
                        }
                    ),
                    "X-Request-ID": "multiplex-resume",
                },
            )
        assert response.status_code == 200
        frames = wire.payloads()
        refused = [
            frame for frame in frames if frame["url"] == "/ui-api/v1/unknown/events"
        ]
        assert [(frame["status"], frame["ended"]) for frame in refused] == [(404, True)]
        resource = [frame for frame in frames if frame["url"] == url]
        assert resource[0]["status"] == 200
        assert resource[-1]["ended"]
        events = [
            json.loads(line.removeprefix("data: "))
            for frame in resource
            if frame["frame"] is not None
            for line in frame["frame"].splitlines()
            if line.startswith("data: ")
        ]
        assert len(events) == expected_events
        assert all(
            DashboardRunExecutionEvent.model_validate(event).context_id
            == LONG_CONTEXT_ID
            for event in events
        )
        assert runtime.history_reads[0] == LogPosition(0)
        assert all(subscription.closed for subscription in runtime.subscriptions)
    finally:
        await runtime.close()
