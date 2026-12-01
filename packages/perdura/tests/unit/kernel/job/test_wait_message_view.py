"""The binding a wait condition reads is the mailbox item the Agent reads.

WAIT-VIEW-001 and WAIT-VIEW-002: for one delivered Message, the `meta` and
`gist` a `cel_condition` is evaluated over are the same values the Task's own
mailbox item returns as `item.meta` and `item.gist`. The relation is asserted
against the real runtime mailbox item rather than against a remembered shape,
so a change to either side that parts them fails here.
"""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
)
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    WakeAlways,
)
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_state import RuntimeMailboxItem
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.wait_message_view import run_wait_message_view
from perdura.primitive.identities import (
    ChannelId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict
from support.rendered_item import prepare_mailbox_binding

_CONTEXT_BROADCAST = MessageVisibility(
    audience=ContextBroadcastAudience(), wake=WakeAlways()
)
_PLAIN = parse_message_name("view.plain")
_ENVELOPE = parse_message_name("view.envelope")
_UNREGISTERED = parse_message_name("view.unregistered")


class _PlainPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int
    secret: str


class _PlainProjection(BaseModel):
    """What the Agent is shown: the value, never the payload's other field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


class _EnvelopePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tool: str
    gist: str


class _EnvelopeProjection(BaseModel):
    """A tool-result envelope: the called tool beside the result's own gist."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool: str
    gist: str


class _PlainPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        assert isinstance(message.data, _PlainPayload)
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(
                _PlainProjection(value=message.data.value)
            )
        )


class _EnvelopePresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        assert isinstance(message.data, _EnvelopePayload)
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(
                _EnvelopeProjection(tool=message.data.tool, gist=message.data.gist)
            )
        )


def _reducer(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _definitions() -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    for name, payload, presentation in (
        (_PLAIN, _PlainPayload, _PlainPresentation()),
        (_ENVELOPE, _EnvelopePayload, _EnvelopePresentation()),
    ):
        registry.register(
            MessageDefinition(
                name=name,
                scope=MessageScope.CONTEXT,
                payload=payload,
                schema_version=SchemaVersion(1),
                reducer=_reducer,
            )
        )
        registry.register_presentation(
            name,
            MessagePresentation(projector=presentation),
            owner="test",
            visibility=_CONTEXT_BROADCAST,
        )
    registry.register(
        MessageDefinition(
            name=_UNREGISTERED,
            scope=MessageScope.CONTEXT,
            payload=_PlainPayload,
            schema_version=SchemaVersion(1),
            reducer=_reducer,
        )
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return definitions


def _message(message_id: str, name: MessageName, payload: BaseModel) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:view"),
            ),
            at=1.0,
        ),
        data=payload,
    )


def _state(*messages: Message) -> ContextState:
    initial = state_with_active_step()
    return initial.model_copy(
        update={
            "inbox": RunInboxState(
                frames=tuple(
                    RunInboxFrame(
                        message_id=message.meta.id,
                        schema_version=SchemaVersion(1),
                        meta=message.meta,
                        payload=message.data.model_dump(mode="json"),
                    )
                    for message in messages
                ),
                deliveries=tuple(
                    RunInboxDelivery(
                        run_id=RUN_ID,
                        message_id=message.meta.id,
                        position=LogPosition(index + 1),
                    )
                    for index, message in enumerate(messages)
                ),
            )
        }
    )


def _mailbox_item(
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> RuntimeMailboxItem:
    """The item this Task reads for one delivered Message."""

    (visible,) = run_message_presentation_pipeline(
        ((SchemaVersion(1), message),),
        definitions=definitions,
        guide_registry=MessageGuideContributionRegistry(),
        context=AgentViewContext(),
    )
    binding = prepare_mailbox_binding(
        (visible,), context_id=CONTEXT_ID, run_id=RUN_ID, step_id=STEP_ID
    )
    return binding.mailbox[3][0]


def test_the_binding_is_the_meta_and_gist_the_mailbox_item_returns() -> None:
    definitions = _definitions()
    message = _message("plain-1", _PLAIN, _PlainPayload(value=7, secret="unseen"))
    view = run_wait_message_view(_state(message), RUN_ID, definitions)

    binding = view(message.meta, message.data)
    item = _mailbox_item(message, definitions)

    assert binding is not None
    assert binding["meta"] == item.meta
    assert binding["gist"] == item.gist
    # Two members and no third: the canonical identity and the unprojected
    # payload the Agent was never shown have no name in the binding.
    assert set(binding) == {"meta", "gist"}
    assert binding["gist"] == {"value": 7}


def test_a_tool_result_envelope_binds_the_inner_gist_on_both_sides() -> None:
    """WAIT-VIEW-002: one rule states how a visible message becomes its gist."""

    definitions = _definitions()
    message = _message(
        "envelope-1",
        _ENVELOPE,
        _EnvelopePayload(tool="file.read", gist="three lines"),
    )
    view = run_wait_message_view(_state(message), RUN_ID, definitions)

    binding = view(message.meta, message.data)
    item = _mailbox_item(message, definitions)

    assert binding is not None
    assert binding["gist"] == item.gist
    assert binding["gist"] == "three lines"


def test_a_name_with_no_registered_presentation_has_no_binding() -> None:
    """WAIT-VIEW-003: the Agent was never shown it, so it reads as nothing."""

    definitions = _definitions()
    message = _message(
        "unregistered-1",
        _UNREGISTERED,
        _PlainPayload(value=1, secret="unseen"),  # pragma: allowlist secret
    )
    view = run_wait_message_view(_state(message), RUN_ID, definitions)

    assert view(message.meta, message.data) is None


def test_a_delivered_candidate_binds_from_its_stored_json_payload() -> None:
    """The planner and the resolution decision hold the frame's JSON payload.

    Both must read the same binding the reducer reads from the decoded
    Message, or a wake and its resolution could disagree.
    """

    definitions = _definitions()
    message = _message("plain-2", _PLAIN, _PlainPayload(value=9, secret="unseen"))
    view = run_wait_message_view(_state(message), RUN_ID, definitions)

    from_model = view(message.meta, message.data)
    from_json = view(message.meta, message.data.model_dump(mode="json"))

    assert from_model is not None
    assert from_model == from_json


def test_a_projector_fault_reaches_the_wait_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(
        self: _PlainPresentation, message: Message, context: AgentViewContext
    ) -> AgentVisibleMessageProjection:
        raise RuntimeError("projector defect")

    monkeypatch.setattr(_PlainPresentation, "__call__", broken)
    message = _message("broken", _PLAIN, _PlainPayload(value=1, secret="unseen"))
    view = run_wait_message_view(_state(message), RUN_ID, _definitions())
    with pytest.raises(RuntimeError, match="projector defect"):
        view(message.meta, message.data)


def test_a_reply_candidate_binds_from_committed_parent_previews() -> None:
    """A same-Step Channel reply is a wait candidate and must project."""

    parent_id = MessageId("parent-posted")
    reply_id = MessageId("reply-posted")
    origin = CommunicationOrigin(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        step_id=STEP_ID,
    )
    parent = PostedCommunicationMessage(
        message_id=parent_id,
        channel_id=ChannelId("channel-1"),
        sender_endpoint_id=context_endpoint_id("other"),
        content=TextMessageContent(
            kind=MessageContentKind.TEXT, text="please check daily"
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1.0),
        origin=origin,
    )
    reply = PostedCommunicationMessage(
        message_id=reply_id,
        channel_id=parent.channel_id,
        sender_endpoint_id=context_endpoint_id(CONTEXT_ID),
        content=TextMessageContent(
            kind=MessageContentKind.TEXT, text="saved the daily check"
        ),
        attachments=(),
        reply_to=parent_id,
        occurred_at=OccurredAt(2.0),
        origin=origin,
    )
    reply_message = Message(
        meta=MessageMeta(
            id=reply_id,
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=reply.sender_endpoint_id,
            ),
            at=OccurredAt(2.0),
            reply_to=parent_id,
        ),
        data=MessagePosted(
            channel_id=reply.channel_id,
            sender_endpoint_id=reply.sender_endpoint_id,
            content=reply.content,
            attachments=(),
            origin=origin,
        ),
    )
    initial = state_with_active_step()
    state = initial.model_copy(
        update={
            "communication": initial.communication.model_copy(
                update={"messages": (parent, reply)}
            ),
            "inbox": RunInboxState(
                frames=(
                    RunInboxFrame(
                        message_id=reply_id,
                        schema_version=SchemaVersion(1),
                        meta=reply_message.meta,
                        payload=reply_message.data.model_dump(mode="json"),
                    ),
                ),
                deliveries=(
                    RunInboxDelivery(
                        run_id=RUN_ID,
                        message_id=reply_id,
                        position=LogPosition(1),
                    ),
                ),
            ),
        }
    )

    binding = run_wait_message_view(state, RUN_ID, context_message_registry())(
        reply_message.meta, reply_message.data
    )

    assert binding is not None
    assert binding["meta"]["name"] == str(MESSAGE_POSTED)
