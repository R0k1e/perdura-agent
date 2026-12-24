"""The conversation the Dashboard reads closes a card the Host would refuse.

An approval that code asked stays answerable until the goal moves on. After
that, and for a card a released Run asked, every positive answer is refused, so
the card reads as no longer answerable.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID
from helpers.native_run_communication import families
from helpers.upgraded_history import upgraded_state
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
    ("asked_by_released_run", "epoch", "closed"),
    [(False, 0, False), (False, 1, True), (True, 0, True)],
)
async def test_a_card_reads_closed_when_a_released_run_asked_or_its_goal_moved_on(
    tmp_path: Path, asked_by_released_run: bool, epoch: int, closed: bool
) -> None:
    context, _, interactions = families(tmp_path)
    posted = await interactions.post_request(
        _waiting_approval(), operator_channel_id(context.context_id), "card"
    )
    current = upgraded_state(
        context.state.model_copy(
            update={
                "record": context.state.record.model_copy(
                    update={"permission_goal_epoch": epoch}
                )
            }
        )
    )
    message = message_by_id(
        current.communication, MessageId(posted["request_message_id"])
    )
    assert message is not None
    if not asked_by_released_run:
        message = message.model_copy(
            update={"content": message.content.model_copy(update={"run_id": None})}
        )

    data = channel_message_view(message, state=current).data

    assert isinstance(data, ChannelInteractionRequestData)
    assert (
        data.lifecycle.state is InteractionRequestLifecycleState.UNANSWERABLE
    ) is closed
