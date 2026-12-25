"""A permission admission reads its answered card after history is released.

A Context whose card was answered long ago, past the newest Messages of its
Channel and read by everyone, releases its history while code still runs.
Its current view still holds every approval card of the current goal epoch
with its answer, so an admission that reads one answers as the complete state
does. The Agent's history of that Channel, and the receipt of a send the call
made before it timed out, read the store as the complete state reads its
Messages.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.communication_state import with_messages
from helpers.live_code_run import code_executor
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import OperationPhase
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
from perdura.infra.runtime.execution.context_network_admission import (
    CallNetworkAdmission,
    ContextNetworkAdmission,
)
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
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
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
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
