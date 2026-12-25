"""Context opening owns its operator Channel and exact parent communication."""

from helpers.context_execution import responsible_descriptor
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.channel_records import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.communication.context_opening import (
    opening_communication_facts,
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.queries import (
    context_channels,
    context_operator_channel,
    members_for_channel,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt


def _opened_communication(
    context_id: ContextId,
    *,
    parent_context_id: ContextId | None = None,
) -> CommunicationState:
    parent = (
        None if parent_context_id is None else responsible_descriptor(parent_context_id)
    )
    state = CommunicationState()
    for fact in opening_communication_facts(
        responsible=responsible_descriptor(context_id),
        parent_endpoint=parent,
        opening_message_id=MessageId(f"opened-{context_id}"),
        occurred_at=OccurredAt(1),
        communication=state,
    ):
        state = reduce_communication(state, fact)
    return state


def test_a_root_context_opens_one_operator_channel() -> None:
    context_id = ContextId("root")
    state = _opened_communication(context_id)

    channels = context_channels(state, context_id)
    assert len(channels) == 1
    assert channels[0].definition.channel_id == operator_channel_id(context_id)
    assert str(channels[0].definition.name) == "Conversation"
    assert {
        member.endpoint.endpoint_id
        for member in members_for_channel(state, operator_channel_id(context_id))
    } == {context_endpoint_id(context_id), dashboard_endpoint_id(context_id)}
    assert context_operator_channel(state, context_id) == channels[0]


def test_a_child_context_opens_parent_communication_before_its_operator_channel() -> (
    None
):
    parent_id, child_id = ContextId("parent"), ContextId("child")
    state = _opened_communication(child_id, parent_context_id=parent_id)

    channels = context_channels(state, child_id)
    parent_channel = state.channel(parent_context_channel_id(child_id, parent_id))
    operator_channel = context_operator_channel(state, child_id)
    assert operator_channel is not None
    assert [item.definition.channel_id for item in channels] == [
        parent_channel.definition.channel_id,
        operator_channel_id(child_id),
    ]
    assert str(parent_channel.definition.name) == "Parent conversation"
    assert {
        member.endpoint.endpoint_id
        for member in members_for_channel(state, parent_channel.definition.channel_id)
    } == {context_endpoint_id(child_id), context_endpoint_id(parent_id)}


def test_siblings_have_distinct_parent_channels_and_exact_membership() -> None:
    parent_id = ContextId("parent")
    first_id, second_id = ContextId("first"), ContextId("second")
    first = _opened_communication(first_id, parent_context_id=parent_id)
    second = _opened_communication(second_id, parent_context_id=parent_id)

    first_channel_id = parent_context_channel_id(first_id, parent_id)
    second_channel_id = parent_context_channel_id(second_id, parent_id)
    assert first_channel_id != second_channel_id
    assert {
        member.endpoint.endpoint_id
        for member in members_for_channel(first, first_channel_id)
    } == {context_endpoint_id(first_id), context_endpoint_id(parent_id)}
    assert {
        member.endpoint.endpoint_id
        for member in members_for_channel(second, second_channel_id)
    } == {context_endpoint_id(second_id), context_endpoint_id(parent_id)}


def test_context_opening_facts_have_stable_identity_for_the_same_intent() -> None:
    context_id, parent_id = ContextId("child"), ContextId("parent")

    def facts() -> tuple:
        return opening_communication_facts(
            responsible=responsible_descriptor(context_id),
            parent_endpoint=responsible_descriptor(parent_id),
            opening_message_id=MessageId("same-opening"),
            occurred_at=OccurredAt(7),
            communication=CommunicationState(),
        )

    assert facts() == facts()
