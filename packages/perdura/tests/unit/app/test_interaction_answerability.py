"""Durable requests remain answerable independently of their requesting Run phase."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.channel import (
    ChannelInteractionRequestData,
    InteractionRequestLifecycleState,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.app.channel_views import message_views
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.rows import MESSAGE, context_record
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import MessageId, RunId

pytestmark = pytest.mark.anyio

_REQUEST = MessageId("request-1")


async def _failed(context: LivedContext, inference: InferenceAdmission) -> None:
    await context.fails(
        inference,
        RunFailure(
            category=ErrorCategory.SANDBOX_FAILED,
            developer=DeveloperDiagnostic(summary="Runtime lost"),
            agent_sentence="Runtime lost",
            exit_code=1,
        ),
    )


async def _working(context: LivedContext, inference: InferenceAdmission) -> None:
    del context, inference


async def _succeeded(context: LivedContext, inference: InferenceAdmission) -> None:
    await context.concludes(inference)


async def _cancelled(context: LivedContext, inference: InferenceAdmission) -> None:
    del inference
    await context.stops()


async def _paused(context: LivedContext, inference: InferenceAdmission) -> None:
    del inference
    await context.pauses()


def _approval(goal: int) -> ApprovalRequest:
    return ApprovalRequest(
        goal_epoch=goal,
        intent=InteractionIntent.APPROVAL,
        title="Approve",
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=ContextPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            context_id=CONTEXT,
                        ),
                        level=PermissionLevel.READ,
                    ),
                ),
                reason="Inspect the participating Context",
            ),
        ),
    )


async def _asking(context: LivedContext, *, approval: bool) -> InferenceAdmission:
    """An Inference answers the person and leaves a card that names it."""

    inference = await context.answers(await context.hears("Inspect it"))
    goal = (await context.read(context_record)).permission_goal_epoch
    # Code asks without a Run now, so only the upgrade leaves a card that names one.
    await _holds(
        context,
        post(
            str(_REQUEST),
            sender=context_endpoint_id(CONTEXT),
            at=context.time,
            channel_id=operator_channel_id(CONTEXT),
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=CONTEXT,
                run_id=RunId(str(inference.origin.operation_id)),
                request=_approval(goal)
                if approval
                else ConfirmationRequest(
                    intent=InteractionIntent.CONFIRMATION,
                    title="Continue",
                    body="Continue with the report?",
                ),
            ),
        ),
    )
    return inference


async def _holds(context: LivedContext, sent: PostCommunicationMessage) -> None:
    held = PostedCommunicationMessage.model_validate(
        sent.model_dump(include=set(PostedCommunicationMessage.model_fields))
    )
    await context.store.step(lambda tx: tx.put(held))


async def _read_state(context: LivedContext) -> InteractionRequestLifecycleState:
    def question(rows):
        held = rows.get(MESSAGE, str(_REQUEST))
        assert held is not None
        return message_views(rows, (held,))

    (view,) = await context.read(question)
    assert isinstance(view.data, ChannelInteractionRequestData)
    return view.data.lifecycle.state


@pytest.mark.parametrize(
    "happens", [_working, _succeeded, _failed, _cancelled, _paused]
)
async def test_any_recorded_run_leaves_its_request_awaiting(
    tmp_path: Path,
    happens: Callable[[LivedContext, InferenceAdmission], Awaitable[None]],
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        inference = await _asking(context, approval=False)
        await happens(context, inference)

        assert await _read_state(context) is (
            InteractionRequestLifecycleState.AWAITING_RESPONSE
        )
    finally:
        await context.close()


async def test_an_answer_given_before_the_run_failed_still_reads_as_answered(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        inference = await _asking(context, approval=True)
        await _holds(
            context,
            post(
                "response-1",
                sender=dashboard_endpoint_id(CONTEXT),
                at=context.time,
                channel_id=operator_channel_id(CONTEXT),
                reply_to=str(_REQUEST),
                content=InteractionResponseContent(
                    kind=MessageContentKind.INTERACTION_RESPONSE,
                    response=ApprovalResponse(
                        intent=InteractionIntent.APPROVAL,
                        decision=ApprovalDecision.APPROVE,
                    ),
                ),
            ),
        )
        await _failed(context, inference)

        # It really was answered; the Run failing afterwards does not unmake that.
        assert await _read_state(context) is InteractionRequestLifecycleState.ANSWERED
    finally:
        await context.close()
