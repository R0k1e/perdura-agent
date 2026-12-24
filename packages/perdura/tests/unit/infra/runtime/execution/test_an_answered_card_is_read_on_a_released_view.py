"""A permission admission reads its answered card after history is released.

A Context whose card was answered long ago, past the newest Messages of its
Channel and read by everyone, releases its history while code still runs.
Its current view still holds every approval card of the current goal epoch
with its answer, so an admission that reads one answers as the complete state
does. The Agent's history of that Channel, and the receipt of a send the call
made before it timed out, read the store as the complete state reads its
Messages.
"""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from helpers.communication_state import with_messages
from helpers.live_code_run import code_executor
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.channel import ChannelHistoryIntent, ChannelOperation
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
)
from perdura.infra.persistence.message_log.held_messages import (
    MESSAGE_PARTITION,
)
from perdura.infra.persistence.message_log.message_index import (
    rebuild_message_index_on,
)
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
)
from perdura.infra.runtime.execution.context_network_admission import (
    CallNetworkAdmission,
    ContextNetworkAdmission,
)
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.execution.run_communication_operations import (
    channel_history_page,
)
from perdura.infra.runtime.stored_messages import SupervisedStoredMessages
from perdura.kernel.communication.interaction_commands import (
    allowed_once_for_code_call,
    cards_of_one_code_call,
    unspent_approval,
)
from perdura.kernel.communication.models import (
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    denied_permission_request,
    pending_permission_request,
)
from perdura.kernel.context.held_messages import RECENT_MESSAGES_PER_CHANNEL
from perdura.kernel.context.history_not_loaded import (
    ContextHistoryNotLoaded,
    MessageNotLoaded,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordValue,
    actor_state_record_key,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
    MessageId,
    OperationId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CALL = OperationId("call")
_TOOL = "communication.channel.send"
_FOLDER = PermissionRequirement(
    object=FilesystemPermissionObject(
        instance_id=InstanceId("local"),
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/srv/outside",
    ),
    level=PermissionLevel.READ_WRITE,
)


@dataclass(frozen=True)
class _Resident:
    state: ContextState

    def resident_state(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state


def _admission(state: ContextState) -> CallNetworkAdmission:
    """The network admission of the call's own traffic, over one resident state."""

    return CallNetworkAdmission(
        call=None,  # allowed_once reads only the resident state
        operation_id=_CALL,
        context=ContextNetworkAdmission(
            context_id=state.record.context_id,
            approval_grants=None,
            contexts=_Resident(state),
            live_permissions=None,
            resource_is_open=lambda: True,
        ),
    )


async def _ask(
    boundary: NativeRunOperationBoundary,
    executor: RunOwnedOperationExecutor,
    requirement: PermissionRequirement,
) -> PostedCommunicationMessage:
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as missing:
            await executor.require_permissions((requirement,), reason="Reach there")
    (card_id,) = missing.value.request_message_ids
    return boundary.state.communication.posted_message(card_id)


def _answered_long_ago(
    state: ContextState,
    card: PostedCommunicationMessage,
    decision: ApprovalDecision,
    *posted: PostedCommunicationMessage,
) -> ContextState:
    """The card answered, then a Channel's worth of Messages, all of them read."""

    answer = card.model_copy(
        update={
            "message_id": MessageId("answer"),
            "reply_to": card.message_id,
            "content": InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL, decision=decision
                ),
            ),
        }
    )
    later = tuple(
        card.model_copy(
            update={
                "message_id": MessageId(f"later-{index}"),
                "reply_to": None,
                "content": TextMessageContent(
                    kind=MessageContentKind.TEXT, text=f"later {index}"
                ),
            }
        )
        for index in range(RECENT_MESSAGES_PER_CHANNEL + 5)
    )
    communication = state.communication
    messages = (*communication.all_messages(), answer, *posted, *later)
    newest = len(messages) - 1
    cursors = tuple(
        cursor.model_copy(
            update={
                "through_message_id": messages[newest].message_id,
                "through_index": newest,
            }
        )
        if cursor.channel_id == card.channel_id
        else cursor
        for cursor in communication.channel_read_cursors
    )
    return state.model_copy(
        update={
            "communication": with_messages(communication, messages).model_copy(
                update={"channel_read_cursors": cursors}
            )
        }
    )


async def _card(
    tmp_path: Path, decision: ApprovalDecision, requirement: PermissionRequirement
):
    card, complete, released, _, _ = await _released(tmp_path, decision, requirement)
    return card, complete, released


async def _released(
    tmp_path: Path,
    decision: ApprovalDecision,
    requirement: PermissionRequirement,
    *posted: Callable[[PostedCommunicationMessage], PostedCommunicationMessage],
):
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(
        boundary, _TOOL, operation_id=_CALL, phase=OperationPhase.EXECUTING
    )
    card = await _ask(boundary, executor, requirement)
    complete = _answered_long_ago(
        boundary.state, card, decision, *(post(card) for post in posted)
    )
    released = complete.current_view()
    assert not released.communication.is_complete
    assert not released.communication.holds_message(MessageId("later-0"))
    return card, complete, released, boundary, executor


async def test_an_allow_once_is_read_for_its_traffic_on_a_released_view(
    tmp_path: Path,
) -> None:
    card, complete, released = await _card(tmp_path, ApprovalDecision.APPROVE, _FOLDER)
    assert cards_of_one_code_call(released, _CALL) == (card.message_id,)
    assert cards_of_one_code_call(complete, _CALL) == (card.message_id,)
    allowed = allowed_once_for_code_call(complete, _CALL)
    assert allowed
    assert allowed_once_for_code_call(released, _CALL) == allowed
    assert unspent_approval(released, _FOLDER) == unspent_approval(complete, _FOLDER)
    # A page the call opened reads its Allow once from the released view.
    assert _admission(released).allowed_once() == _admission(complete).allowed_once()


async def test_a_refusal_stands_on_a_released_view(tmp_path: Path) -> None:
    card, complete, released = await _card(tmp_path, ApprovalDecision.DENY, _FOLDER)
    record = complete.record
    asked = {
        "context_id": record.context_id,
        "goal_epoch": record.permission_goal_epoch,
        "requirement": _FOLDER,
    }
    refused = denied_permission_request(
        released.communication, stands=lambda posted: True, **asked
    )
    assert refused is not None
    assert refused.message_id == card.message_id
    assert refused == denied_permission_request(
        complete.communication, stands=lambda posted: True, **asked
    )
    assert pending_permission_request(released.communication, **asked) is None


def _store(path: Path, state: ContextState) -> SupervisedStoredMessages:
    """The Context's Messages as its store keeps them, paged below their count."""

    connection = sqlite3.connect(path)
    with connection:
        connection.execute(
            "CREATE TABLE actor_state_root "
            "(singleton INTEGER PRIMARY KEY, scope TEXT, owner_id TEXT)"
        )
        connection.execute(
            "INSERT INTO actor_state_root VALUES (1, 'context', ?)",
            (str(state.record.context_id),),
        )
        connection.execute(
            "CREATE TABLE actor_state_record (partition TEXT, record_key TEXT, "
            "ordinal INTEGER, payload_json TEXT, payload_sha256 TEXT, "
            "last_changed_position INTEGER, PRIMARY KEY (partition, record_key))"
        )
        for order, message in enumerate(state.communication.all_messages()):
            record = ActorStateRecordValue.capture(
                partition=MESSAGE_PARTITION,
                record_key=actor_state_record_key(str(message.message_id)),
                ordinal=order,
                payload=message,
            )
            connection.execute(
                "INSERT INTO actor_state_record VALUES (?, ?, ?, ?, ?, 1)",
                (
                    MESSAGE_PARTITION.value,
                    str(record.record_key),
                    order,
                    pack_record_payload(str(record.payload_json)),
                    str(record.payload_sha256),
                ),
            )
        rebuild_message_index_on(connection)
    connection.close()
    return SupervisedStoredMessages(
        path,
        context_id=state.record.context_id,
        through=state.communication.message_count,
    )


@pytest.mark.parametrize(
    ("operation", "paged"),
    [
        pytest.param(
            ChannelOperation.MESSAGES,
            {"limit": 4, "cursor": "later-2"},
            id="messages-before-the-view",
        ),
        pytest.param(ChannelOperation.THREAD, {"limit": 4}, id="thread-of-the-card"),
    ],
)
async def test_the_agent_history_pages_the_store_on_a_released_view(
    tmp_path: Path, operation: ChannelOperation, paged: dict
) -> None:
    card, complete, released = await _card(tmp_path, ApprovalDecision.APPROVE, _FOLDER)
    intent = ChannelHistoryIntent(
        channel_id=card.channel_id,
        reply_to_message_id=(
            card.message_id if operation is ChannelOperation.THREAD else None
        ),
        **paged,
    )
    roots = {"instance_root": tmp_path, "private_root": tmp_path / "private"}
    # Without the store, the released view has no history to page.
    with pytest.raises(ContextHistoryNotLoaded):
        await channel_history_page(released, operation, intent, **roots)
    stored = _store(tmp_path / "context.sqlite3", complete)
    page = await channel_history_page(
        released, operation, intent, **roots, reads=stored
    )
    assert page == await channel_history_page(complete, operation, intent, **roots)
    assert page.get("messages") or page.get("replies")


def _sent_by_the_call(card: PostedCommunicationMessage) -> PostedCommunicationMessage:
    """The Message the call's send posted, under the identity the send derives."""

    return card.model_copy(
        update={
            "message_id": derive_message_id(
                CommandId(f"syscall:{_CALL}:{ChannelOperation.SEND.value}"), 0
            ),
            "reply_to": None,
            "content": TextMessageContent(kind=MessageContentKind.TEXT, text="sent"),
        }
    )


@dataclass(frozen=True)
class _StoredContexts:
    """The boundary's Context reads, with the store's pages of its Messages."""

    boundary: NativeRunOperationBoundary
    stored: SupervisedStoredMessages

    def __getattr__(self, name: str) -> object:
        return getattr(self.boundary, name)

    async def stored_messages(
        self, context_id: ContextId, *, through: int
    ) -> SupervisedStoredMessages:
        assert through == self.stored.through
        return self.stored


async def test_a_send_accepted_before_the_timeout_reads_on_a_released_view(
    tmp_path: Path,
) -> None:
    card, complete, released, boundary, executor = await _released(
        tmp_path, ApprovalDecision.APPROVE, _FOLDER, _sent_by_the_call
    )
    sent = _sent_by_the_call(card)
    assert not released.communication.holds_message(sent.message_id)
    # Only the store knows the send the released view no longer holds.
    with pytest.raises(MessageNotLoaded):
        released.communication.stores_message(sent.message_id)
    boundary.state = complete
    receipt = await executor.accepted_channel_send_result({})
    assert receipt is not None
    assert receipt["message_id"] == str(sent.message_id)
    boundary.state = released
    stored = _store(tmp_path / "context.sqlite3", complete)
    reading = replace(executor, contexts=_StoredContexts(boundary, stored))
    assert await reading.accepted_channel_send_result({}) == receipt
