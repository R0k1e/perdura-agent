"""Model approval disclosure leaves canonical Operator authority intact."""

from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, responsible_descriptor
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.abi.plugin.channel import (
    AgentChannelInteractionRequestData,
    ModelPermissionRequestView,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    ServicePermissionObject,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.channel_use_cases import (
    agent_channel_message_view,
    channel_message_view,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    MEMBER_ADDED,
    ChannelCreated,
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    MemberAdded,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.communication.transform import CommunicationMessagePresentation
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DeliveryAbandoned
from perdura.kernel.delivery.models import (
    DeliveryAbandonReason,
    DeliveryError,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
)
from perdura.kernel.delivery.transform import project_delivery_failure
from perdura.kernel.execution.agent_projection import (
    delivery_model_disclosure_bindings,
    message_preview_text,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)

_CONTEXT = ContextId("context-model-approval")
_ENDPOINT = "https://model-private.example/v1"
_REFERENCE = "private_model_credential_reference"
_PROVIDER_ARGS = "private_provider_arguments"


def _posted(disclosure: PermissionDisclosureContext) -> PostedCommunicationMessage:
    request = ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title=f"{_ENDPOINT} {_REFERENCE} {_PROVIDER_ARGS}",
        goal_epoch=0,
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=ServicePermissionObject(
                            instance_id=InstanceId("instance"),
                            owner=IMProfileOwner.instance(),
                            service_identity="model-native-definition",
                            endpoint_identity=_ENDPOINT,
                        ),
                        level=PermissionLevel.READ,
                    ),
                ),
                reason=f"{_ENDPOINT} {_REFERENCE} {_PROVIDER_ARGS}",
            ),
        ),
    )
    return PostedCommunicationMessage(
        message_id=MessageId("model-approval"),
        channel_id=ChannelId("operator-channel"),
        sender_endpoint_id=context_endpoint_id(_CONTEXT),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=RunId("run-model"),
            request=request,
            permission_disclosure=disclosure,
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1),
        origin=None,
    )


def _state(posted: PostedCommunicationMessage) -> ContextState:
    bound = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                instructions="Research",
            ),
            communication=CommunicationState(messages=(posted,)),
        )
    )
    communication = bound.communication
    for index, (name, payload) in enumerate(
        (
            (
                CHANNEL_CREATED,
                ChannelCreated(
                    channel=ChannelDefinition(
                        channel_id=posted.channel_id,
                        name=ChannelName("Operator approvals"),
                    )
                ),
            ),
            (
                MEMBER_ADDED,
                MemberAdded(
                    channel_id=posted.channel_id, endpoint_id=posted.sender_endpoint_id
                ),
            ),
        )
    ):
        communication = reduce_communication(
            communication,
            Message(
                meta=MessageMeta(
                    id=MessageId(f"approval-channel-fact-{index}"),
                    name=name,
                    at=OccurredAt(0),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        component_id=RuntimeComponentId("communication"),
                        content_authority=MessageAuthority.RUNTIME,
                    ),
                ),
                data=payload,
            ),
        )
    return bound.model_copy(update={"communication": communication})


@pytest.mark.parametrize("private", (True, False))
def test_model_approval_echo_and_history_obey_host_disclosure(
    tmp_path: Path,
    private: bool,
) -> None:
    disclosure = (
        PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
        )
        if private
        else PermissionDisclosureContext()
    )
    posted = _posted(disclosure)
    state = _state(posted)
    message = Message(
        meta=MessageMeta(
            id=posted.message_id,
            name=MESSAGE_POSTED,
            at=posted.occurred_at,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=posted.sender_endpoint_id
            ),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=posted.channel_id,
            sender_endpoint_id=posted.sender_endpoint_id,
            content=posted.content,
            attachments=(),
        ),
    )
    echo = CommunicationMessagePresentation()(
        message, AgentViewContext(viewer_endpoint_id=posted.sender_endpoint_id)
    )
    history = agent_channel_message_view(posted, state=state, private_root=tmp_path)
    operator = channel_message_view(posted, state=state)
    assert isinstance(posted.content, InteractionRequestContent)
    assert operator.data.request == posted.content.request
    assert _ENDPOINT in operator.model_dump_json()
    assert _REFERENCE in operator.model_dump_json()
    assert _PROVIDER_ARGS in operator.model_dump_json()
    assert isinstance(history.data, AgentChannelInteractionRequestData)
    if private:
        assert isinstance(history.data.request, ModelPermissionRequestView)
        assert history.data.request.model_id == "selected-model"
        assert history.data.request.intent is InteractionIntent.APPROVAL
        assert (
            history.data.request.disclosure is PermissionDisclosure.MODEL_CONFIGURATION
        )
        for serialized in (history.model_dump_json(), str(echo.data)):
            assert _ENDPOINT not in serialized
            assert _REFERENCE not in serialized
            assert _PROVIDER_ARGS not in serialized
        assert (
            message_preview_text(posted, communication=state.communication)
            == "selected-model"
        )
    else:
        assert history.data.request == posted.content.request
        assert _ENDPOINT in str(echo.data)
        assert _REFERENCE in str(echo.data)
        assert _PROVIDER_ARGS in str(echo.data)


def test_reply_preview_does_not_recover_private_model_card_title() -> None:
    posted = _posted(
        PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
        )
    )
    response = PostedCommunicationMessage(
        message_id=MessageId("model-approval-answer"),
        channel_id=posted.channel_id,
        sender_endpoint_id=posted.sender_endpoint_id,
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.DENY
            ),
        ),
        attachments=(),
        reply_to=posted.message_id,
        occurred_at=OccurredAt(2),
        origin=None,
    )
    assert (
        message_preview_text(
            response, communication=CommunicationState(messages=(posted, response))
        )
        == "selected-model"
    )


def _failed_delivery_state(posted: PostedCommunicationMessage) -> ContextState:
    state = _state(posted)
    responsible = responsible_descriptor(_CONTEXT)
    run = RunRecord(
        invocation=RunInvocation(
            context_id=_CONTEXT,
            run_id=RunId("run-model"),
            operation_id=OperationId("model-operation"),
        ),
        responsible_endpoint_id=posted.sender_endpoint_id,
        driver=responsible.driver,
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        permission_goal_epoch=0,
        system_recovery_ceiling=3,
    )
    delivery = DeliveryRecord(
        delivery_id=DeliveryId("model-delivery"),
        message_id=posted.message_id,
        endpoint_id=posted.sender_endpoint_id,
        provider_target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider="test-provider",
            chat_id="operator",
            profile_id=None,
            profile_owner=None,
            binding=HostControlDeliveryBinding(),
        ),
        phase=DeliveryPhase.ABANDONED,
        completed_attempts=1,
        abandon_reason=DeliveryAbandonReason.TERMINAL_FAILURE,
        last_error=DeliveryError(
            category=DeliveryErrorCategory.PROVIDER_REJECTION,
            detail=f"provider echoed {_ENDPOINT} {_REFERENCE} {_PROVIDER_ARGS}",
        ),
    )
    return state.model_copy(
        update={"runs": (run,), "delivery": DeliveryState(deliveries=(delivery,))}
    )


@pytest.mark.parametrize("private", (True, False))
def test_agent_channel_delivery_error_disclosure_preserves_operator_diagnostics(
    tmp_path: Path, private: bool
) -> None:
    posted = _posted(
        PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
        )
        if private
        else PermissionDisclosureContext()
    )
    state = _failed_delivery_state(posted)
    operator = channel_message_view(posted, state=state)
    agent = agent_channel_message_view(posted, state=state, private_root=tmp_path)
    assert operator.data.lifecycle.error is not None
    assert _ENDPOINT in operator.data.lifecycle.error.detail
    assert _REFERENCE in operator.data.lifecycle.error.detail
    assert isinstance(agent.data, AgentChannelInteractionRequestData)
    assert agent.data.lifecycle.state == operator.data.lifecycle.state
    assert agent.data.lifecycle.delivery_id == operator.data.lifecycle.delivery_id
    assert agent.data.lifecycle.error is not None
    assert agent.data.lifecycle.error.category == operator.data.lifecycle.error.category
    if private:
        assert _ENDPOINT not in agent.data.lifecycle.error.detail
        assert _REFERENCE not in agent.data.lifecycle.error.detail
        assert _PROVIDER_ARGS not in agent.data.lifecycle.error.detail
    else:
        assert agent.data.lifecycle.error == operator.data.lifecycle.error


@pytest.mark.parametrize("private", (True, False))
def test_actual_delivery_projection_joins_only_its_canonical_request(
    private: bool,
) -> None:
    posted = _posted(
        PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
        )
        if private
        else PermissionDisclosureContext()
    )
    state = _failed_delivery_state(posted)
    delivery = state.delivery.require(DeliveryId("model-delivery"))
    assert delivery.last_error is not None
    failure = Message(
        meta=MessageMeta(
            id=MessageId("delivery-abandoned"),
            name=DELIVERY_ABANDONED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                component_id=RuntimeComponentId("delivery"),
                content_authority=MessageAuthority.RUNTIME,
            ),
            at=OccurredAt(2),
        ),
        data=DeliveryAbandoned(
            delivery_id=delivery.delivery_id,
            message_id=delivery.message_id,
            reason=DeliveryAbandonReason.TERMINAL_FAILURE,
            error=delivery.last_error,
        ),
    )
    bindings = delivery_model_disclosure_bindings(state, (failure,))
    visible = project_delivery_failure(
        failure, AgentViewContext(delivery_model_disclosures=bindings)
    )
    if private:
        assert visible.data["model_id"] == "selected-model"
        assert _ENDPOINT not in str(visible.data)
        assert _REFERENCE not in str(visible.data)
        assert _PROVIDER_ARGS not in str(visible.data)
    else:
        detail = visible.data["error_detail"]
        assert isinstance(detail, str)
        assert _ENDPOINT in detail
    with pytest.raises(KeyError):
        delivery_model_disclosure_bindings(_state(posted), (failure,))


def test_private_disclosure_cannot_be_attached_to_a_confirmation() -> None:
    with pytest.raises(ValueError):
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=RunId("run-model"),
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Proceed"
            ),
            permission_disclosure=PermissionDisclosureContext(
                kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
            ),
        )


def test_cross_context_text_still_projects_without_unrelated_delivery_facts() -> None:
    posted = _posted(PermissionDisclosureContext())
    state = _state(posted)
    sender = context_endpoint_id(ContextId("another-context"))
    message = Message(
        meta=MessageMeta(
            id=MessageId("cross-context-text"),
            name=MESSAGE_POSTED,
            at=OccurredAt(3),
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=sender
            ),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=posted.channel_id,
            sender_endpoint_id=sender,
            content=TextMessageContent(
                kind=MessageContentKind.TEXT, text="Results are ready"
            ),
            attachments=(),
        ),
    )
    context = AgentViewContext(
        delivery_model_disclosures=delivery_model_disclosure_bindings(state, (message,))
    )
    visible = CommunicationMessagePresentation()(message, context)
    assert visible.data["content"]["text"] == "Results are ready"
