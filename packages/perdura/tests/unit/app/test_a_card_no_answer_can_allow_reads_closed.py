"""The conversation the Dashboard reads closes a card the Host would refuse.

A waiting approval stays answerable while its Run runs or waits on it, also
after the Step that asked ended. When the Run settled or the goal moved on,
every positive answer is refused, so the card reads as no longer answerable.
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID
from helpers.native_run_communication import families
from perdura.abi.plugin.channel import (
    ChannelInteractionRequestData,
    InteractionRequestLifecycleState,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest, InteractionIntent
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PluginBindingPermissionObject,
)
from perdura.app.channel_use_cases import channel_message_view
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.run.models import RunPhase
from perdura.primitive.identities import InstanceId, MessageId


def _waiting_approval() -> ApprovalRequest:
    return ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title="Install or enable a plugin",
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=PluginBindingPermissionObject(
                            instance_id=InstanceId("local"),
                            context_id=LONG_CONTEXT_ID,
                            package_name="hn-top10",
                        ),
                        level=PermissionLevel.READ_WRITE,
                    ),
                ),
                reason="installing or enabling a plugin",
            ),
        ),
        goal_epoch=0,
    )


@pytest.mark.parametrize(
    ("phase", "epoch", "closed"),
    [
        (RunPhase.RUNNING, 0, False),
        (RunPhase.WAITING, 0, False),
        (RunPhase.WAITING, 1, True),
        (RunPhase.SUCCEEDED, 0, True),
        (RunPhase.FAILED, 0, True),
        (RunPhase.CANCELLED, 0, True),
    ],
)
async def test_a_card_reads_closed_when_its_run_ended_or_its_goal_moved_on(
    tmp_path, phase, epoch, closed
):
    context, _, interactions = families(tmp_path)
    posted = await interactions.post_request(
        _waiting_approval(), operator_channel_id(context.context_id), "card"
    )
    request_id = MessageId(posted["request_message_id"])
    [run] = context.state.runs
    current = context.state.model_copy(
        update={
            "record": context.state.record.model_copy(
                update={"permission_goal_epoch": epoch}
            ),
            "runs": (run.model_copy(update={"phase": phase}),),
        }
    )
    message = message_by_id(current.communication, request_id)
    assert message is not None

    data = channel_message_view(message, state=current).data

    assert isinstance(data, ChannelInteractionRequestData)
    assert (
        data.lifecycle.state is InteractionRequestLifecycleState.UNANSWERABLE
    ) is closed
