"""The conversation the Dashboard reads closes a card the Host would refuse.

An approval that code asked stays answerable until the goal moves on. After
that, and for a card a released Run asked, every positive answer is refused, so
the card reads as no longer answerable.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import AGENT, post
from helpers.lived_context import open_lived_context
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
from perdura.app.channel_views import message_views
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.primitive.identities import InstanceId, RunId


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
                            context_id=CONTEXT,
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
    context = await open_lived_context(tmp_path / "context.db")
    card = post(
        "card",
        sender=AGENT,
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CONTEXT,
            run_id=RunId("released-run") if asked_by_released_run else None,
            request=_waiting_approval(),
        ),
    )
    held = PostedCommunicationMessage.model_validate(
        card.model_dump(include=set(PostedCommunicationMessage.model_fields))
    )
    try:
        await context.store.step(
            lambda tx: tx.put(
                held,
                tx.context.model_copy(update={"permission_goal_epoch": epoch}),
            )
        )
        (view,) = await context.store.read(lambda rows: message_views(rows, (held,)))
    finally:
        await context.close()

    assert isinstance(view.data, ChannelInteractionRequestData)
    assert view.data.lifecycle.state is (
        InteractionRequestLifecycleState.UNANSWERABLE
        if closed
        else InteractionRequestLifecycleState.AWAITING_RESPONSE
    )
