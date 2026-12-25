"""A permission admission reads its answered card after many later Messages.

A card answered long ago, past a Channel's worth of newer Messages, is still
read from the Context's rows while code runs: an admission that reads it
answers as it did right after the answer.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.code_call_operations import CodeCallContext, open_code_call_context
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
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
from perdura.kernel.communication.card_queries import (
    allowed_once_for_call,
    cards_of_call,
    denied_card,
    pending_card,
    unspent_approval,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.context.rows import context_of
from perdura.primitive.identities import InstanceId, MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_TOOL = "communication.channel.send"
_LATER = 100
_FOLDER = PermissionRequirement(
    object=FilesystemPermissionObject(
        instance_id=InstanceId("local"),
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/srv/outside",
    ),
    level=PermissionLevel.READ_WRITE,
)


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


async def _answered(context: CodeCallContext, decision: ApprovalDecision):
    """A call of code asks for the folder, and the person answers its card."""

    call = await context.records_call(_TOOL, phase=OperationPhase.EXECUTING)
    executor = context.executor(call)
    async with context.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as missing:
            await executor.require_permissions((_FOLDER,), reason="Reach there")
    (card_id,) = missing.value.request_message_ids
    await context.held.happens(
        RESOLVE_INTERACTION,
        ResolveInteraction(
            context_id=context.context_id,
            run_id=None,
            channel_id=operator_channel_id(context.context_id),
            sender_endpoint_id=dashboard_endpoint_id(context.context_id),
            request_message_id=card_id,
            response_message_id=MessageId("answer"),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=decision
            ),
            policy_message_ids=(MessageId("answer:policy"),),
            secret_bindings=(),
            occurred_at=OccurredAt(context.held.time),
        ),
    )
    return call.operation_id, card_id


async def _later_messages(context: CodeCallContext) -> None:
    for index in range(_LATER):
        await context.held.hears(f"later {index}")


async def test_an_allow_once_is_read_for_its_traffic_on_a_released_view(
    context: CodeCallContext,
) -> None:
    call, card_id = await _answered(context, ApprovalDecision.APPROVE)
    admission = CallNetworkAdmission(
        call=None,  # allowed_once reads only the rows
        operation_id=call,
        context=ContextNetworkAdmission(
            context_id=context.context_id,
            approval_grants=None,
            contexts=context,
            live_permissions=None,
            resource_is_open=lambda: True,
        ),
    )

    async def read():
        return (
            await context.rows(lambda rows: cards_of_call(rows, call)),
            await context.rows(lambda rows: allowed_once_for_call(rows, call)),
            await context.rows(
                lambda rows: unspent_approval(rows, context_of(rows), _FOLDER)
            ),
            admission.allowed_once(),
        )

    answered = await read()
    assert answered[0] == (card_id,)
    assert answered[1]
    await _later_messages(context)
    # A page the call opened reads its Allow once from the stored card.
    assert await read() == answered


async def test_a_refusal_stands_on_a_released_view(context: CodeCallContext) -> None:
    _call, card_id = await _answered(context, ApprovalDecision.DENY)
    await _later_messages(context)
    refused, pending = await context.rows(
        lambda rows: (
            denied_card(
                rows,
                _FOLDER,
                goal_epoch=context_of(rows).permission_goal_epoch,
                stands=lambda posted: True,
            ),
            pending_card(
                rows, _FOLDER, goal_epoch=context_of(rows).permission_goal_epoch
            ),
        )
    )
    assert refused is not None
    assert refused.message_id == card_id
    assert pending is None
