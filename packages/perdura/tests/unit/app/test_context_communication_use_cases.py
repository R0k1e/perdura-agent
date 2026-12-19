"""Native conversation reads retain canonical identity and stream lifetime."""

from pathlib import Path

import anyio
import pytest
from helpers.context_plugin_services import _call
from helpers.context_stream_reads import ContextStreamReads
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext, long_context
from helpers.long_context_reads import call_context
from helpers.native_external_runs import native_external_runs
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import ChannelMessageView, ChannelRunInboxDeliveryView
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.channel_use_cases import (
    ChannelUseCases,
    channel_message_view,
    endpoint_identity,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.channels.commands import (
    MarkChannelSeenRequest,
    MessageRequest,
)
from perdura.contracts.public.channels.views import ChannelEventKind
from perdura.kernel.communication.channel_commands import RENAME_CHANNEL
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.kernel.communication.read_cursor_commands import ADVANCE_READ_CURSOR
from perdura.kernel.communication.reducer import EndpointProjection
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    REQUEST_CONTEXT_CLOSE,
    FinalizeContextClose,
    RequestContextClose,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepError,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import MessageLogClosed
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.models import (
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from pydantic import ValidationError
from returns.result import Failure


class _EndingReads(ContextStreamReads):
    async def read_after(self, context_id, position, *, limit):
        await self.local.aclose()
        return ()


class _ClosedLogReads(ContextStreamReads):
    async def read_after(self, context_id, position, *, limit):
        raise MessageLogClosed(
            location="SQLiteMessageLog.read_after",
            path=Path("context/domain.db"),
            scope=MessageScope.CONTEXT,
        )


@pytest.mark.parametrize("runtime_type", [_EndingReads, _ClosedLogReads])
async def test_channel_stream_ends_normally_when_its_source_closes(runtime_type):
    runtime = runtime_type()
    stream = (
        await ChannelUseCases(runtime).open_stream(
            LONG_CONTEXT_ID,
            operator_channel_id(LONG_CONTEXT_ID),
            call_context=call_context(),
        )
    ).unwrap()
    try:
        assert [event async for event in stream] == []
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


@pytest.mark.parametrize("error_type", [ContextAccessDenied, RuntimeError])
async def test_channel_stream_propagates_authorization_and_unknown_failures(error_type):
    error = error_type("Source refused")

    class FailingReads(ContextStreamReads):
        async def read_after(self, context_id, position, *, limit):
            raise error

    runtime = FailingReads()
    stream = (
        await ChannelUseCases(runtime).open_stream(
            LONG_CONTEXT_ID,
            operator_channel_id(LONG_CONTEXT_ID),
            call_context=call_context(),
        )
    ).unwrap()
    try:
        with pytest.raises(error_type) as failure:
            await anext(stream)
        assert failure.value is error
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


async def test_channel_stream_cancellation_propagates_and_closes_subscription():
    waiting = anyio.Event()
    cancelled = anyio.Event()

    class WaitingReads(ContextStreamReads):
        async def read_after(self, context_id, position, *, limit):
            waiting.set()
            return ()

    runtime = WaitingReads()
    stream = (
        await ChannelUseCases(runtime).open_stream(
            LONG_CONTEXT_ID,
            operator_channel_id(LONG_CONTEXT_ID),
            call_context=call_context(),
        )
    ).unwrap()

    async def consume():
        try:
            await anext(stream)
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            raise

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(consume)
            await waiting.wait()
            tasks.cancel_scope.cancel()
        assert cancelled.is_set()
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


def _replace_state(runtime, state):
    runtime.fixture = LongContext(state=state, log=runtime.fixture.log)


def _receiving_step(
    state, message_id, *, identity="receiver", requeued=False, retained=False
):
    terminal = None
    if requeued or retained:
        terminal = StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            error=StepError(
                category=ErrorCategory.UNKNOWN,
                developer=DeveloperDiagnostic(summary="Interrupted"),
                agent_sentence="Interrupted",
                location="test",
            ),
            failure_origin=StepFailureOrigin.RUNTIME_INTERRUPTED,
            interruption=StepInterruptionEvidence(
                recovered_by=RuntimeComponentId("test.recovery"),
                execution=StepExecutionEvidence(
                    code_began=retained, outcome_unknown_operation_ids=()
                ),
                inbox_disposition=(
                    InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
                    if retained
                    else InterruptedInboxDisposition.REQUEUED
                ),
            ),
        )
    return StepProjection(
        context_id=state.record.context_id,
        run_id=state.runs[0].invocation.run_id,
        step_id=StepId(identity),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"{identity}:started"),
        started_at=OccurredAt(100),
        inbox_message_ids=(message_id,),
        terminal=terminal,
        terminal_message_id=MessageId(f"{identity}:exit") if terminal else None,
        terminal_at=OccurredAt(101) if terminal else None,
    )


def _inbox(state, message, phase, *, step_id=None, run_id=None):
    source = _message_fact(message)
    return RunInboxState(
        frames=(
            RunInboxFrame(
                message_id=message.message_id,
                schema_version=SchemaVersion(1),
                meta=source.meta,
                payload=source.data.model_dump(mode="json"),
            ),
        ),
        deliveries=(
            RunInboxDelivery(
                run_id=run_id or state.runs[0].invocation.run_id,
                message_id=message.message_id,
                position=LogPosition(1),
                phase=phase,
                reserved_by_step_id=step_id,
            ),
        ),
    )


def _message_fact(message):
    return Message(
        meta=MessageMeta(
            id=message.message_id,
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.channel"),
            ),
            at=message.occurred_at,
        ),
        data=MessagePosted(
            channel_id=message.channel_id,
            sender_endpoint_id=message.sender_endpoint_id,
            content=message.content,
            attachments=message.attachments,
            origin=message.origin,
        ),
    )


@pytest.mark.parametrize(
    "platform,is_operator", [("dashboard", True), ("feishu", False)]
)
def test_sender_operator_role_comes_from_the_typed_transport_not_the_name(
    platform, is_operator
):
    state = long_context(runs=1, steps_per_run=1, messages_per_run=1).state
    endpoint_id = im_session_endpoint_id(platform, "default", "named-user")
    endpoint = EndpointProjection(
        endpoint=CommunicationEndpoint(
            endpoint_id=endpoint_id,
            descriptor=ImEndpointDescriptor(
                kind=EndpointKind.IM,
                platform=platform,
                connection="default",
                session="named-user",
                name="Operator",
                owner_context_id=state.record.context_id,
                profile_id=None,
                profile_owner=None,
            ),
        ),
        registered_at=OccurredAt(1),
    )
    state = state.model_copy(
        update={
            "communication": state.communication.model_copy(
                update={"endpoints": (*state.communication.endpoints, endpoint)}
            )
        }
    )
    identity = endpoint_identity(state, endpoint_id)
    assert identity.is_operator is is_operator
    assert identity.is_user is True
    assert identity.display_name == "Operator"


def test_channel_run_inbox_delivery_view_enforces_phase_step_and_unique_owner_contract():
    pending = ChannelRunInboxDeliveryView(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        phase=RunInboxDeliveryPhase.PENDING,
        step_id=None,
        run_failed=False,
    )
    reserved = pending.model_copy(
        update={"phase": RunInboxDeliveryPhase.RESERVED, "step_id": StepId("receiver")}
    )
    assert pending.model_dump(mode="json") == {
        "context_id": "long-context",
        "run_id": "run-0",
        "phase": "pending",
        "step_id": None,
        "run_failed": False,
    }
    assert reserved.step_id == StepId("receiver")
    with pytest.raises(ValidationError):
        ChannelRunInboxDeliveryView(
            **{**pending.model_dump(), "step_id": StepId("receiver")}
        )
    with pytest.raises(ValidationError):
        ChannelRunInboxDeliveryView(
            **{**pending.model_dump(), "phase": RunInboxDeliveryPhase.CONSUMED}
        )
    state = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=1,
    ).state
    view = channel_message_view(state.communication.messages[0], state=state)
    with pytest.raises(ValidationError):
        ChannelMessageView.model_validate(
            {**view.model_dump(), "run_inbox_deliveries": [pending, pending]}
        )
    foreign = pending.model_copy(update={"context_id": ContextId("foreign")})
    assert (
        len(
            ChannelMessageView.model_validate(
                {**view.model_dump(), "run_inbox_deliveries": [pending, foreign]}
            ).run_inbox_deliveries
        )
        == 2
    )


@pytest.mark.parametrize(
    "phase,step_kind,expected",
    [
        (RunInboxDeliveryPhase.PENDING, "none", None),
        (RunInboxDeliveryPhase.RESERVED, "live", "receiver"),
        (RunInboxDeliveryPhase.CONSUMED, "after-requeue", "receiver"),
        (RunInboxDeliveryPhase.CONSUMED, "retained", "retained"),
    ],
)
@pytest.mark.parametrize("closed", [False, True])
async def test_channel_history_projects_exact_receiving_step(
    phase, step_kind, expected, closed
):
    runtime = ContextStreamReads()
    state = runtime.fixture.state
    message = state.communication.messages[0]
    steps = ()
    if step_kind == "live":
        steps = (_receiving_step(state, message.message_id),)
    elif step_kind == "after-requeue":
        steps = (
            _receiving_step(
                state, message.message_id, identity="requeued", requeued=True
            ),
            _receiving_step(state, message.message_id),
        )
    elif step_kind == "retained":
        steps = (
            _receiving_step(
                state, message.message_id, identity="retained", retained=True
            ),
        )
    state = state.model_copy(
        update={
            "steps": steps,
            "inbox": _inbox(
                state,
                message,
                phase,
                step_id=StepId("receiver")
                if phase is RunInboxDeliveryPhase.RESERVED
                else None,
            ),
            "record": state.record.model_copy(
                update={
                    "lifecycle": ContextLifecycle.CLOSED
                    if closed
                    else ContextLifecycle.OPEN
                }
            ),
        }
    )
    _replace_state(runtime, state)
    try:
        page = (
            await ChannelUseCases(runtime).list_messages(
                LONG_CONTEXT_ID, message.channel_id, call_context=call_context()
            )
        ).unwrap()
        projected = next(
            item for item in page.messages if item.message_id == message.message_id
        )
        assert [
            item.model_dump(mode="json") for item in projected.run_inbox_deliveries
        ] == [
            {
                "context_id": "long-context",
                "run_id": "run-0",
                "phase": phase.value,
                "step_id": expected,
                "run_failed": False,
            }
        ]
        assert runtime.history_reads == []
    finally:
        await runtime.close()


def test_group_channel_projects_each_run_delivery_once_in_canonical_order():
    state = long_context(
        runs=2,
        steps_per_run=1,
        messages_per_run=1,
    ).state
    message = state.communication.messages[0]
    inbox = _inbox(state, message, RunInboxDeliveryPhase.PENDING)
    second = inbox.deliveries[0].model_copy(
        update={
            "run_id": RunId("run-1"),
            "phase": RunInboxDeliveryPhase.RESERVED,
            "reserved_by_step_id": StepId("second-step"),
        }
    )
    state = state.model_copy(
        update={
            "steps": (),
            "inbox": RunInboxState(
                frames=inbox.frames, deliveries=(*inbox.deliveries, second)
            ),
        }
    )
    deliveries = channel_message_view(message, state=state).run_inbox_deliveries
    assert [(d.context_id, d.run_id, d.phase, d.step_id) for d in deliveries] == [
        (LONG_CONTEXT_ID, RunId("run-0"), RunInboxDeliveryPhase.PENDING, None),
        (
            LONG_CONTEXT_ID,
            RunId("run-1"),
            RunInboxDeliveryPhase.RESERVED,
            StepId("second-step"),
        ),
    ]


def test_consumed_channel_delivery_refuses_missing_receiving_step():
    state = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=1,
    ).state
    message = state.communication.messages[0]
    state = state.model_copy(
        update={
            "steps": (),
            "inbox": _inbox(state, message, RunInboxDeliveryPhase.CONSUMED),
        }
    )
    with pytest.raises(ValidationError):
        channel_message_view(message, state=state)


@pytest.mark.parametrize(
    ("phase", "receivers", "accepted"),
    [
        ("pending", (), True),
        ("pending", ("claim",), False),
        ("reserved", ("step",), True),
        ("reserved", ("claim",), False),
        ("consumed", (), False),
        ("consumed", ("step",), True),
        ("consumed", ("inference",), True),
        ("consumed", ("claim",), True),
        ("consumed", ("inference", "claim"), False),
    ],
)
def test_a_delivery_names_the_one_receiver_its_phase_requires(
    phase: str, receivers: tuple[str, ...], accepted: bool
):
    fields = {
        "step": {"step_id": "receiver"},
        "inference": {"inference_operation_id": "inference"},
        "claim": {"claimed_by": {"kind": "code", "consumer_id": "operation"}},
    }
    row: dict[str, object] = {
        "context_id": LONG_CONTEXT_ID,
        "run_id": "run-0",
        "phase": phase,
        "step_id": None,
        "run_failed": False,
    }
    for receiver in receivers:
        row |= fields[receiver]
    if accepted:
        ChannelRunInboxDeliveryView.model_validate(row)
    else:
        with pytest.raises(ValidationError):
            ChannelRunInboxDeliveryView.model_validate(row)


def test_channel_attachment_projects_resource_identity_without_a_filesystem_path():
    state = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=1,
    ).state
    message = state.communication.messages[0].model_copy(
        update={
            "attachments": (
                ResourceAttachment(resource_id=ResourceId("report"), name="report.txt"),
            )
        }
    )
    digest = ResourceDigest("a" * 64)
    state = state.model_copy(
        update={
            "resources": ResourceState(
                scope=ResourceScope.CONTEXT,
                records=(
                    ResourceRecord(
                        resource_id=ResourceId("report"),
                        digest=digest,
                        size=7,
                        media_type=MediaType("text/plain"),
                        locator=canonical_resource_locator(digest),
                    ),
                ),
            )
        }
    )
    view = channel_message_view(message, state=state)
    assert [item.model_dump(mode="json") for item in view.attachments] == [
        {"resource_id": "report", "name": "report.txt", "media_type": "text/plain"}
    ]


async def test_channel_queries_and_mutations_use_native_owner_state_and_canonical_receipts(
    tmp_path,
):
    context_id = ContextId("personal")
    channel_id = operator_channel_id(context_id)
    async with native_external_runs(tmp_path) as opened:
        service = ChannelUseCases(opened.bootstrap.runtime)
        channels = (
            await service.list_channels(context_id, call_context=call_context())
        ).unwrap()
        assert [channel.channel_id for channel in channels] == [channel_id]
        first = (
            await service.send_message(
                context_id,
                channel_id,
                MessageRequest(message="hello"),
                call_context=_call("send"),
            )
        ).unwrap()
        reply = (
            await service.send_message(
                context_id,
                channel_id,
                MessageRequest(
                    message="reply body", reply_to_message_id=first.message_id
                ),
                call_context=_call("reply"),
            )
        ).unwrap()
        renamed = (
            await service.rename_channel(
                context_id, channel_id, "Operations", call_context=_call("rename")
            )
        ).unwrap()
        assert renamed.name == "Operations"
        seen = (
            await service.mark_channel_seen(
                context_id,
                channel_id,
                MarkChannelSeenRequest(through_message_id=reply.message_id),
                call_context=_call("seen"),
            )
        ).unwrap()
        assert seen.last_seen_info_message_id == reply.message_id
        page = (
            await service.list_messages(
                context_id, channel_id, call_context=call_context()
            )
        ).unwrap()
        response = next(
            item for item in page.messages if item.message_id == reply.message_id
        )
        assert response.meta.reply_parent.message_id == first.message_id
        assert response.meta.sender_identity.context_id == context_id
        assert response.meta.sender_identity.is_user
        state = await opened.contexts.snapshot(context_id)
        assert (
            state.communication.posted_message(reply.message_id).reply_to
            == first.message_id
        )
        for key, name in (
            ("send", POST_MESSAGE),
            ("reply", POST_MESSAGE),
            ("rename", RENAME_CHANNEL),
            ("seen", ADVANCE_READ_CURSOR),
        ):
            receipt = await opened.contexts.read_command_receipt(
                context_id, derive_ingress_command_id(_call(key).idempotency_key, name)
            )
            assert receipt is not None


async def _close_context(opened, context_id):
    for name, model in (
        (REQUEST_CONTEXT_CLOSE, RequestContextClose),
        (FINALIZE_CONTEXT_CLOSE, FinalizeContextClose),
    ):
        state = await opened.contexts.snapshot(context_id)
        command_id = CommandId(f"close:{name}")
        await opened.commands.submit(
            context_id,
            Command(
                command_id=command_id,
                name=name,
                data=model(
                    context_id=context_id,
                    expected_revision=state.record.revision,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=opened.instance.command_time(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test.close"),
                    ),
                ),
            ),
            deadline=create_local_deadline(5),
        )
    closed = await opened.contexts.snapshot(context_id)
    assert closed.record.lifecycle is ContextLifecycle.CLOSED
    return closed


@pytest.mark.parametrize("operation", ["send", "rename"])
async def test_closed_context_history_remains_readable_but_mutations_refuse(
    tmp_path, operation
):
    context_id = ContextId("personal")
    channel_id = operator_channel_id(context_id)
    async with native_external_runs(tmp_path) as opened:
        service = ChannelUseCases(opened.bootstrap.runtime)
        posted = (
            await service.send_message(
                context_id,
                channel_id,
                MessageRequest(message="Retained"),
                call_context=_call("before-close"),
            )
        ).unwrap()
        before = await _close_context(opened, context_id)
        assert (
            await service.list_messages(
                context_id, channel_id, call_context=call_context()
            )
        ).unwrap().messages[0].message_id == posted.message_id
        if operation == "send":
            result = await service.send_message(
                context_id,
                channel_id,
                MessageRequest(message="Refused"),
                call_context=_call("denied"),
            )
        else:
            result = await service.rename_channel(
                context_id, channel_id, "Refused", call_context=_call("denied")
            )
        assert isinstance(result, Failure)
        assert result.failure().kind.value == "forbidden"
        assert await opened.contexts.snapshot(context_id) == before


async def test_a_closed_context_admits_the_readers_cursor_advance_and_nothing_else(
    tmp_path,
):
    context_id = ContextId("personal")
    channel_id = operator_channel_id(context_id)
    async with native_external_runs(tmp_path) as opened:
        service = ChannelUseCases(opened.bootstrap.runtime)
        posted = (
            await service.send_message(
                context_id,
                channel_id,
                MessageRequest(message="Retained"),
                call_context=_call("before-close"),
            )
        ).unwrap()
        before = await _close_context(opened, context_id)
        seen = (
            await service.mark_channel_seen(
                context_id,
                channel_id,
                MarkChannelSeenRequest(through_message_id=posted.message_id),
                call_context=_call("read-after-close"),
            )
        ).unwrap()
        assert seen.last_seen_info_message_id == posted.message_id
        after = await opened.contexts.snapshot(context_id)
        assert after.record == before.record
        assert after.communication.messages == before.communication.messages


class _DrainingReads(ContextStreamReads):
    async def read_after(self, context_id, position, *, limit):
        page = await super().read_after(context_id, position, limit=limit)
        if not page:
            await self.local.aclose()
        return page


@pytest.mark.parametrize("cause", ["message", "reserved", "requeued", "internal"])
async def test_channel_stream_resumes_cursor_and_projects_only_affected_messages(cause):
    runtime = _DrainingReads()
    state = runtime.fixture.state
    message = state.communication.messages[0]
    at = LogPosition(100)
    if cause == "message":
        fact = _message_fact(message)
    else:
        step = _receiving_step(state, message.message_id, requeued=cause == "requeued")
        if cause == "internal":
            step = step.model_copy(
                update={"inbox_message_ids": (MessageId("internal-receipt"),)}
            )
        if cause == "requeued":
            fact = Message(
                meta=MessageMeta(
                    id=step.terminal_message_id,
                    name=STEP_EXIT_RECORDED,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test.stream"),
                    ),
                    at=OccurredAt(101),
                ),
                data=StepExitRecorded(
                    context_id=LONG_CONTEXT_ID,
                    run_id=step.run_id,
                    step_id=step.step_id,
                    attempt=step.attempt,
                    terminal=step.terminal,
                    execution=None,
                    transition=RunContinue(),
                    phase=RunPhase.RUNNING,
                ),
            )
            inbox = _inbox(state, message, RunInboxDeliveryPhase.PENDING)
        else:
            fact = Message(
                meta=MessageMeta(
                    id=step.started_message_id,
                    name=STEP_STARTED,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test.stream"),
                    ),
                    at=OccurredAt(100),
                ),
                data=StepStarted(step=step),
            )
            inbox = _inbox(
                state, message, RunInboxDeliveryPhase.RESERVED, step_id=step.step_id
            )
        state = state.model_copy(update={"steps": (step,), "inbox": inbox})
    _replace_state(runtime, state.model_copy(update={"log_position": at}))
    runtime.messages = (
        (LogPosition(99), SchemaVersion(1), _message_fact(message)),
        (at, SchemaVersion(1), fact),
    )
    stream = (
        await ChannelUseCases(runtime).open_stream(
            LONG_CONTEXT_ID,
            message.channel_id,
            after_cursor=encode_message_log_cursor(
                LogPosition(99),
                context_id=LONG_CONTEXT_ID,
                channel_id=message.channel_id,
            ),
            call_context=call_context(),
        )
    ).unwrap()
    try:
        events = [event async for event in stream]
        if cause == "internal":
            assert events == []
        else:
            assert len(events) == 1
            event = events[0]
            assert event.kind is (
                ChannelEventKind.MESSAGE
                if cause == "message"
                else ChannelEventKind.MESSAGE_UPDATED
            )
            assert event.data.message_id == message.message_id
            if cause in ("reserved", "requeued"):
                delivery = event.data.run_inbox_deliveries[0]
                assert delivery.phase is (
                    RunInboxDeliveryPhase.RESERVED
                    if cause == "reserved"
                    else RunInboxDeliveryPhase.PENDING
                )
                assert delivery.step_id == (
                    StepId("receiver") if cause == "reserved" else None
                )
            assert event.cursor == encode_message_log_cursor(
                at,
                context_id=LONG_CONTEXT_ID,
                channel_id=message.channel_id,
                event_index=0,
            )
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()


async def test_channel_stream_rechecks_authority_before_reading_changed_history():
    runtime = ContextStreamReads()
    stream = (
        await ChannelUseCases(runtime).open_stream(
            LONG_CONTEXT_ID,
            operator_channel_id(LONG_CONTEXT_ID),
            call_context=call_context(),
        )
    ).unwrap()
    runtime.denied = True
    try:
        with pytest.raises(ContextAccessDenied):
            await anext(stream)
        assert runtime.history_reads == []
        assert runtime.subscriptions[0].closed
    finally:
        await stream.aclose()
        await runtime.close()
