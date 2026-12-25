"""Durable requests remain answerable independently of their requesting Run phase."""

from __future__ import annotations

import pytest
from helpers.context_execution import responsible_descriptor
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.app.interaction_use_cases import interaction_request_lifecycle
from perdura.kernel.communication.attention_queries import attention_summary
from perdura.kernel.communication.channel_commands import MemberAdded
from perdura.kernel.communication.endpoint_commands import EndpointRegistered
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    ChannelCreated,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import NativeOperationState
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)

_CONTEXT = ContextId("context-1")
_RUN = RunId("run-1")
_CHANNEL = ChannelId("channel:context-ui")
_REQUEST = MessageId("request-1")

RECORDED_PHASES = tuple(RunPhase)


def _fact(
    message_id: str,
    name: object,
    payload: object,
    *,
    at: float,
    reply_to: MessageId | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("answerability-test"),
            ),
            at=OccurredAt(at),
            reply_to=reply_to,
        ),
        data=payload,
    )


def _state_with_open_request() -> CommunicationState:
    context_endpoint = context_endpoint_id(_CONTEXT)
    reader = dashboard_endpoint_id(str(_CONTEXT))
    facts = (
        _fact(
            "endpoint-context",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=context_endpoint,
                    descriptor=responsible_descriptor(_CONTEXT),
                )
            ),
            at=1.0,
        ),
        _fact(
            "endpoint-reader",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=reader,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform="dashboard",
                        connection="default",
                        session=str(_CONTEXT),
                        name="Dashboard",
                        owner_context_id=_CONTEXT,
                        profile_id=None,
                        profile_owner=None,
                    ),
                )
            ),
            at=2.0,
        ),
        _fact(
            "channel",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=_CHANNEL,
                    name=ChannelName("Context UI"),
                )
            ),
            at=3.0,
        ),
        _fact(
            "member-context",
            MEMBER_ADDED,
            MemberAdded(channel_id=_CHANNEL, endpoint_id=context_endpoint),
            at=4.0,
        ),
        _fact(
            "member-reader",
            MEMBER_ADDED,
            MemberAdded(channel_id=_CHANNEL, endpoint_id=reader),
            at=5.0,
        ),
        _fact(
            str(_REQUEST),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHANNEL,
                sender_endpoint_id=context_endpoint,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=_CONTEXT,
                    run_id=_RUN,
                    request=ApprovalRequest(
                        goal_epoch=0,
                        intent=InteractionIntent.APPROVAL,
                        title="Approve",
                        permissions=(
                            PermissionRequest(
                                requirements=(
                                    PermissionRequirement(
                                        object=ContextPermissionObject(
                                            instance_id=LOCAL_INSTANCE_ID,
                                            context_id=_CONTEXT,
                                        ),
                                        level=PermissionLevel.READ,
                                    ),
                                ),
                                reason="Inspect the participating Context",
                            ),
                        ),
                    ),
                ),
                attachments=(),
                origin=None,
            ),
            at=10.0,
        ),
    )
    state = CommunicationState()
    for fact in facts:
        state = reduce_communication(state, fact)
    return state


def test_a_request_with_missing_run_is_unanswerable() -> None:
    lifecycle = interaction_request_lifecycle(
        communication=_state_with_open_request(),
        operations=NativeOperationState(),
        request_message_id=_REQUEST,
        owning_run_phase=None,
    )

    assert lifecycle.state is InteractionRequestLifecycleState.UNANSWERABLE


@pytest.mark.parametrize("phase", RECORDED_PHASES)
def test_any_recorded_run_leaves_its_request_awaiting(phase: RunPhase) -> None:
    lifecycle = interaction_request_lifecycle(
        communication=_state_with_open_request(),
        operations=NativeOperationState(),
        request_message_id=_REQUEST,
        owning_run_phase=phase,
    )

    assert lifecycle.state is InteractionRequestLifecycleState.AWAITING_RESPONSE


def test_an_answer_given_before_the_run_failed_still_reads_as_answered() -> None:
    reader = dashboard_endpoint_id(str(_CONTEXT))
    answered = reduce_communication(
        _state_with_open_request(),
        _fact(
            "response-1",
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHANNEL,
                sender_endpoint_id=reader,
                content=InteractionResponseContent(
                    kind=MessageContentKind.INTERACTION_RESPONSE,
                    response=ApprovalResponse(
                        intent=InteractionIntent.APPROVAL,
                        decision=ApprovalDecision.APPROVE,
                    ),
                ),
                attachments=(),
                origin=None,
            ),
            at=11.0,
            reply_to=_REQUEST,
        ),
    )

    lifecycle = interaction_request_lifecycle(
        communication=answered,
        operations=NativeOperationState(),
        request_message_id=_REQUEST,
        owning_run_phase=RunPhase.FAILED,
    )

    # It really was answered; the Run failing afterwards does not unmake that.
    assert lifecycle.state is InteractionRequestLifecycleState.ANSWERED


def test_attention_drops_a_request_with_unavailable_owner() -> None:
    summary = attention_summary(
        _state_with_open_request(),
        dashboard_endpoint_id(str(_CONTEXT)),
        unanswerable_runs=frozenset({(_CONTEXT, _RUN)}),
    )

    assert summary.pending_request_count == 0
    assert summary.first_pending_request_message_id is None


@pytest.mark.parametrize("phase", RECORDED_PHASES)
def test_attention_keeps_a_request_that_can_still_be_acted_on(
    phase: RunPhase,
) -> None:
    summary = attention_summary(
        _state_with_open_request(),
        dashboard_endpoint_id(str(_CONTEXT)),
        unanswerable_runs=frozenset(),
    )

    assert summary.pending_request_count == 1
    assert summary.first_pending_request_message_id == _REQUEST
