"""An idle native Agent waits only for a reply when its open work awaits a person."""

import pytest
from helpers.communication_state import (
    channel_with_members,
    context_endpoint,
    merge_communication_states,
    operator_channel_state,
)
from helpers.history_rows import HeldRows
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reply_wait import waits_only_for_reply
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWait,
    WorkWaitKind,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)

pytestmark = pytest.mark.contract_family("runtime.execution")

_OWNER = ContextId("waiting-owner")
_PEER = ContextId("waiting-peer")
_AGENTS = ChannelId("waiting-agents")

_CARD = InteractionRequestContent(
    kind=MessageContentKind.INTERACTION_REQUEST,
    context_id=_OWNER,
    run_id=None,
    request=ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION,
        title="Send the draft?",
        body="It is ready.",
    ),
)


def _posted(
    message_id: str, content: MessageContent, channel_id: ChannelId
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(message_id),
        channel_id=channel_id,
        sender_endpoint_id=context_endpoint_id(_OWNER),
        content=content,
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(2),
        origin=None,
    )


def _state(*waits: WorkWait | None) -> ContextState:
    communication = merge_communication_states(
        operator_channel_state(_OWNER),
        channel_with_members(
            _AGENTS, "Agents", (context_endpoint(_OWNER), context_endpoint(_PEER))
        ),
    ).model_copy(
        update={
            "messages": (
                _posted("card", _CARD, operator_channel_id(_OWNER)),
                _posted(
                    "question",
                    TextMessageContent(kind=MessageContentKind.TEXT, text="Which?"),
                    operator_channel_id(_OWNER),
                ),
                _posted(
                    "to-agent",
                    TextMessageContent(kind=MessageContentKind.TEXT, text="Done?"),
                    _AGENTS,
                ),
            )
        }
    )
    return ContextState(
        record=ContextRecord(
            context_id=_OWNER,
            parent_context_id=None,
            layer=AgentRole.WORKSPACE,
            instructions="Draft the note",
        ),
        communication=communication,
        work=WorkState(
            items=tuple(
                WorkItemRecord(
                    work_item_id=WorkItemId(f"item-{index}"),
                    context_id=_OWNER,
                    goal=f"Item {index}",
                    phase=WorkPhase.ACTIVE,
                    waiting_for=wait,
                )
                for index, wait in enumerate(waits)
            )
        ),
    )


def _waits(state: ContextState) -> bool:
    return HeldRows.of(state).ask(waits_only_for_reply)


def _message(target: str) -> WorkWait:
    return WorkWait(kind=WorkWaitKind.MESSAGE, target_id=target)


def test_an_agent_with_nothing_open_waits_for_nothing() -> None:
    assert not _waits(_state())


def test_open_work_waiting_on_a_card_or_a_question_to_a_person_waits_only_for_a_reply() -> (
    None
):
    assert _waits(_state(_message("card"), _message("question")))


@pytest.mark.parametrize(
    "wait",
    [
        None,
        _message("to-agent"),
        _message("missing"),
        WorkWait(kind=WorkWaitKind.OPERATION, target_id="o_running"),
        WorkWait(kind=WorkWaitKind.WORK_ITEM, target_id="item-0"),
    ],
    ids=["no-wait", "agent-message", "unknown-message", "operation", "work-item"],
)
def test_open_work_awaiting_anything_but_a_person_is_more_than_a_reply(
    wait: WorkWait | None,
) -> None:
    assert not _waits(_state(_message("card"), wait))
