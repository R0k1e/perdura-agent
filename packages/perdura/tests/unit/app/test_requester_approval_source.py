"""Automatic approval routing rejects unrelated or ambiguous canonical input."""

import pytest
from helpers.communication_state import (
    complete_communication,
    context_endpoint,
    with_messages,
)
from helpers.inbox_entries import inbox_entry
from helpers.long_context_history import long_context
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.prepared_communication_targets import requester_approval_source
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    EndpointProjection,
)
from perdura.kernel.context.code_run_state import (
    CodeRunState,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.conversation import (
    RunCommunicationOrigin,
)
from perdura.kernel.inbox.models import InboxState
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.primitive.identities import (
    ChannelId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)


def _source(*, released: bool = False):
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    owner = state.record.context_id
    run = state.runs[-1]
    channel = ChannelId("exact-requester-channel")
    endpoint_id = im_session_endpoint_id("feishu", "main", "exact-chat")
    profile_owner = IMProfileOwner.instance()
    endpoint = CommunicationEndpoint(
        endpoint_id=endpoint_id,
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform="feishu",
            connection="main",
            session="exact-chat",
            name="Requesting operator",
            owner_context_id=owner,
            profile_id=gateway_profile_id(profile_owner, "feishu", "main"),
            profile_owner=profile_owner,
        ),
    )
    message = PostedCommunicationMessage(
        message_id=MessageId("canonical-incoming-user-message"),
        channel_id=channel,
        sender_endpoint_id=endpoint_id,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="Read my File"),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1),
        origin=None,
    )
    state = state.model_copy(
        update={
            "communication": complete_communication(
                channels=(
                    ChannelProjection(
                        definition=ChannelDefinition(
                            channel_id=channel, name=ChannelName("Requester")
                        ),
                        created_at=OccurredAt(1),
                    ),
                ),
                endpoints=(
                    context_endpoint(owner),
                    EndpointProjection(endpoint=endpoint, registered_at=OccurredAt(1)),
                ),
                memberships=(
                    ChannelMembership(channel_id=channel, endpoint_id=endpoint_id),
                    ChannelMembership(
                        channel_id=channel, endpoint_id=run.responsible_endpoint_id
                    ),
                ),
                messages=(message,),
            ),
            "inbox": InboxState(),
        }
    )
    origin = RunCommunicationOrigin(
        channel_id=channel, source_context_id=owner, message_id=message.message_id
    )
    admission = InferenceAdmission(
        context_id=owner,
        origin=ContextInferenceOrigin(
            run_id=RunId("asking-run") if released else None,
            operation_id=OperationId("current-inference"),
            input_message_id=message.message_id,
        ),
        admission_message_id=MessageId("current-inference-admitted"),
        admitted_at=OccurredAt(1),
        request_message_id=message.message_id,
        communication_origin=origin,
        configuration_ref=configuration_ref(run.configuration),
        request_flags=RequestFlags(),
        permission_goal_epoch=run.permission_goal_epoch,
        goal_revision=0,
        responsible_endpoint_id=run.responsible_endpoint_id,
        lifecycle=InferenceLifecycle(),
        legacy_proof_message_id=MessageId("released-proof") if released else None,
    )
    claim = (
        InputClaim(kind=InputClaimKind.RUN, consumer_id="asking-run")
        if released
        else InputClaim(
            kind=InputClaimKind.INFERENCE,
            consumer_id=str(admission.origin.operation_id),
        )
    )
    state = state.model_copy(
        update={
            "runs": (),
            "steps": (),
            "code_runs": CodeRunState(admissions=(admission,)),
            "inbox": InboxState(
                entries=(
                    inbox_entry(
                        message.message_id,
                        source_context_id=owner,
                        source_message_id=message.message_id,
                        channel_id=channel,
                        position=LogPosition(1),
                        claimed_by=claim,
                    ),
                )
            ),
        }
    )
    return state, admission, endpoint, channel


@pytest.mark.parametrize("released", (False, True))
def test_the_recorded_im_source_is_one_exact_destination(released: bool):
    state, admission, endpoint, channel = _source(released=released)
    assert requester_approval_source(state, admission.origin) == (channel, endpoint)


@pytest.mark.parametrize("released", (False, True))
@pytest.mark.parametrize(
    "change",
    ("no-origin", "agent-sender", "detached", "reattached", "ambiguous", "closed"),
)
def test_unproven_requester_routes_do_not_select_an_im_destination(change, released):
    state, admission, endpoint, _channel = _source(released=released)
    if change == "no-origin":
        state = state.model_copy(
            update={
                "code_runs": CodeRunState(
                    admissions=(
                        admission.model_copy(update={"communication_origin": None}),
                    )
                )
            }
        )
    elif change == "closed":
        state = state.model_copy(
            update={
                "communication": state.communication.model_copy(
                    update={
                        "channels": (
                            state.communication.channels[0].model_copy(
                                update={"is_open": False}
                            ),
                        )
                    }
                )
            }
        )
    elif change == "agent-sender":
        state = state.model_copy(
            update={
                "communication": with_messages(
                    state.communication,
                    (
                        state.communication.all_messages()[0].model_copy(
                            update={
                                "sender_endpoint_id": admission.responsible_endpoint_id
                            }
                        ),
                    ),
                )
            }
        )
    elif change in {"detached", "reattached"}:
        members = tuple(
            item
            for item in state.communication.memberships
            if item.endpoint_id != endpoint.endpoint_id
        )
        if change == "reattached":
            members += (
                ChannelMembership(
                    channel_id=ChannelId("another-channel"),
                    endpoint_id=endpoint.endpoint_id,
                ),
            )
        state = state.model_copy(
            update={
                "communication": state.communication.model_copy(
                    update={"memberships": members}
                )
            }
        )
    else:
        (read,) = state.inbox.all_entries()
        state = state.model_copy(
            update={
                "inbox": InboxState(
                    entries=(
                        read,
                        inbox_entry(
                            MessageId("another-input"),
                            source_context_id=state.record.context_id,
                            source_message_id=MessageId("another-message"),
                            channel_id=ChannelId("another-channel"),
                            position=LogPosition(2),
                            claimed_by=read.claimed_by,
                        ),
                    )
                )
            }
        )
    assert requester_approval_source(state, admission.origin) is None


@pytest.mark.parametrize("continued", (False, True))
@pytest.mark.parametrize("foreign_claimed", (False, True))
def test_native_requester_uses_only_its_exact_inference_claims(
    continued: bool, foreign_claimed: bool
) -> None:
    state, template, endpoint, channel = _source()
    communication_origin = template.communication_origin
    assert communication_origin is not None
    owner = state.record.context_id

    def admission(identity: str) -> InferenceAdmission:
        return template.model_copy(
            update={
                "origin": template.origin.model_copy(
                    update={"operation_id": OperationId(identity)}
                ),
                "admission_message_id": MessageId(f"{identity}-admitted"),
            }
        )

    current = admission("current-inference")
    original = current
    if continued:
        original = admission("original-inference").model_copy(
            update={
                "lifecycle": InferenceLifecycle(
                    phase=InferencePhase.PAUSED,
                    terminal_message_id=MessageId("original-ended"),
                    settled_at=OccurredAt(2),
                )
            }
        )
        current = current.model_copy(
            update={"continued_from": original.origin.operation_id}
        )
    claim = InputClaim(
        kind=InputClaimKind.INFERENCE,
        consumer_id=str(original.origin.operation_id),
    )
    state = state.model_copy(
        update={
            "code_runs": CodeRunState(
                admissions=(original, current) if continued else (current,)
            ),
            "inbox": InboxState(
                entries=(
                    inbox_entry(
                        communication_origin.message_id,
                        source_context_id=owner,
                        source_message_id=communication_origin.message_id,
                        channel_id=channel,
                        position=LogPosition(1),
                        claimed_by=claim,
                    ),
                    inbox_entry(
                        MessageId("unrelated-input"),
                        source_context_id=owner,
                        source_message_id=MessageId("another-message"),
                        channel_id=ChannelId("another-channel"),
                        position=LogPosition(2),
                        claimed_by=(
                            InputClaim(
                                kind=InputClaimKind.INFERENCE,
                                consumer_id=str(current.origin.operation_id),
                            )
                            if foreign_claimed
                            else None
                        ),
                    ),
                )
            ),
        }
    )
    assert requester_approval_source(state, current.origin) == (
        None if foreign_claimed else (channel, endpoint)
    )
