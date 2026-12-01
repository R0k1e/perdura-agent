"""Audience and wake declarations resolve against native Context and Run state."""

from __future__ import annotations

from helpers.communication_state import channel_with_members, context_endpoint
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    OTHER_RUN_ID,
    OTHER_STEP_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
    state_with_prior_run,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import (
    ChannelMemberAudience,
    OwnRunAudience,
    WakeWhen,
)
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.tool.handle_ready import CodeHandleIdentity, HandleReady
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageAddressing,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.inbox_projection import project_run_inbox, resolve_run_delivery
from perdura.primitive.identities import (
    ChannelId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    SchemaVersion,
    StepSeq,
)
from pydantic import BaseModel

_CHANNEL_ID = ChannelId("channel-visibility")


def _message(name, data: BaseModel, *, message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:visibility"),
            ),
            at=OccurredAt(1.0),
        ),
        data=data,
    )


def _resolve(state, run_id, message: Message):
    return resolve_run_delivery(
        state,
        state.run(run_id),
        SchemaVersion(1),
        message,
        context_message_registry(),
    )


def _wakes(state, run_id, message):
    projected = state.model_copy(
        update={
            "inbox": project_run_inbox(
                state,
                position=LogPosition(state.log_position + 1),
                schema_version=SchemaVersion(1),
                message=message,
                definitions=context_message_registry(),
            )
        }
    )
    return context_input_wakes(
        projected, message.meta.id, context_message_registry(), run_id=run_id
    )


def _handle_ready_message() -> Message:
    return _message(
        HANDLE_READY,
        HandleReady(
            operation_id=OperationId("operation-visibility"),
            context_id=CONTEXT_ID,
            owner_run_id=RUN_ID,
            identity=CodeHandleIdentity(
                code_id="code-visibility",
                name="visibility_probe",
            ),
            operation="tool.outcome",
            status=OperationOutcome.SUCCEEDED,
        ),
        message_id="handle-ready-1",
    )


def test_a_handle_ready_audience_reaches_its_owner_run_only() -> None:
    """`handle.ready` names the Run that owns the operation."""

    definitions = context_message_registry()
    state = state_with_prior_run()
    message = _handle_ready_message()
    owner = _resolve(state, RUN_ID, message)
    other = _resolve(state, OTHER_RUN_ID, message)
    visibility = definitions.resolve_visibility(message.meta.name)

    assert isinstance(visibility.audience, OwnRunAudience)
    assert visibility.audience.field == "owner_run_id"
    assert owner is not None
    assert _wakes(state, RUN_ID, message) is True
    assert other is None


def _step_report(*, text_output: str) -> Message:
    return _message(
        STEP_REPORT,
        StepReport(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=STEP_ID,
            index=StepSeq(0),
            mode=StepMode.NORMAL,
            outcome=StepReportOutcome.COMPLETED,
            text_output=text_output,
        ),
        message_id="step-report-with-stdout",
    )


def test_stdout_observation_wakes_its_run_even_when_the_step_completed() -> None:
    state = state_with_prior_run()
    report = _step_report(text_output="printed output")

    owner = _resolve(state, RUN_ID, report)
    other = _resolve(state, OTHER_RUN_ID, report)

    assert owner is not None
    assert _wakes(state, RUN_ID, report) is True
    assert other is None


def _posted(
    addressing: MessageAddressing,
    *,
    message_id: str,
    origin_run_id=OTHER_RUN_ID,
) -> Message:
    return _message(
        MESSAGE_POSTED,
        MessagePosted(
            channel_id=_CHANNEL_ID,
            sender_endpoint_id=context_endpoint(str(CONTEXT_ID)).endpoint.endpoint_id,
            content=TextMessageContent(
                kind=MessageContentKind.TEXT,
                text="hello",
            ),
            attachments=(),
            origin=CommunicationOrigin(
                context_id=CONTEXT_ID,
                run_id=origin_run_id,
                step_id=STEP_ID if origin_run_id == RUN_ID else OTHER_STEP_ID,
            ),
            addressing=addressing,
        ),
        message_id=message_id,
    )


def _channel_state():
    state = state_with_prior_run()
    return state.model_copy(
        update={
            "communication": channel_with_members(
                _CHANNEL_ID,
                "Visibility channel",
                (context_endpoint(str(CONTEXT_ID)),),
            )
        }
    )


def test_a_sender_receives_its_directed_post_without_waking_a_prior_execution() -> None:
    """The sender retains its own echo; a prior execution stays settled."""

    state = _channel_state()
    message = _posted(
        MessageAddressing.DIRECTED,
        message_id="posted-own-echo",
        origin_run_id=RUN_ID,
    )

    sender = _resolve(state, RUN_ID, message)
    other = _resolve(state, OTHER_RUN_ID, message)

    assert sender is not None
    assert _wakes(state, RUN_ID, message) is False
    assert other is None


def test_a_channel_member_audience_requires_context_membership() -> None:
    definitions = context_message_registry()
    message = _posted(MessageAddressing.DIRECTED, message_id="posted-directed")
    member = _resolve(_channel_state(), RUN_ID, message)
    non_member = _resolve(state_with_active_step(), RUN_ID, message)
    audience = definitions.resolve_visibility(MESSAGE_POSTED).audience

    assert isinstance(audience, ChannelMemberAudience)
    assert audience.channel_field == "channel_id"
    assert member is not None
    assert _wakes(_channel_state(), RUN_ID, message) is True
    assert non_member is None


def test_ambient_channel_traffic_is_narrowed_by_the_admit_condition() -> None:
    state = _channel_state()

    directed = _resolve(
        state,
        RUN_ID,
        _posted(MessageAddressing.DIRECTED, message_id="posted-directed"),
    )
    ambient = _resolve(
        state,
        RUN_ID,
        _posted(MessageAddressing.AMBIENT, message_id="posted-ambient"),
    )

    assert directed is not None
    assert ambient is None


def test_a_wait_outcome_wakes_the_run_in_its_owning_context() -> None:
    definitions = context_message_registry()
    message = _message(
        CONTEXT_CHANGED,
        ContextChanged(
            lines=(
                WorkChangeLine(
                    transition=WorkChangeTransition.WAIT_RESOLVED,
                    goal="Wait for the answer",
                    owner_context_id=CONTEXT_ID,
                ),
            )
        ),
        message_id="context-changed-wait-resolved-1",
    )
    state = state_with_active_step()
    delivery = _resolve(state, RUN_ID, message)
    visibility = definitions.resolve_visibility(CONTEXT_CHANGED)

    assert isinstance(visibility.wake, WakeWhen)
    assert visibility.wake.condition.rule.strip() != ""
    assert delivery is not None
    assert _wakes(state, RUN_ID, message) is True
