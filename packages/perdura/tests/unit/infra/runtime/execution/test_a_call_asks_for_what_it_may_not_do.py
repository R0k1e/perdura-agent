"""A call that needs more than its Context allows asks a person, once."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from helpers.permission_call import check_call_permissions as _needs
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PluginBindingPermissionObject,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.permissions import (
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import MESSAGE, context_record
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
)

pytestmark = pytest.mark.anyio


def _outside(path: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
        ),
        level=PermissionLevel.READ_WRITE,
    )


_ONE, _TWO = _outside("/srv/one.txt"), _outside("/srv/two.txt")


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        yield held
    finally:
        await held.close()


async def _asks(
    context: LivedContext,
    call: NativeOperationRecord,
    *requirements: PermissionRequirement,
) -> tuple[MessageId, ...]:
    with pytest.raises(PermissionRequiredError) as asked:
        await _needs(context, call, *requirements)
    return asked.value.request_message_ids


async def _answers(
    context: LivedContext, card: MessageId, decision: ApprovalDecision
) -> None:
    context_id = context.store.context_id
    await context.happens(
        RESOLVE_INTERACTION,
        ResolveInteraction(
            context_id=context_id,
            run_id=None,
            channel_id=operator_channel_id(context_id),
            sender_endpoint_id=dashboard_endpoint_id(context_id),
            request_message_id=card,
            response_message_id=MessageId(f"{card}:answer"),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=decision
            ),
            policy_message_ids=()
            if decision is ApprovalDecision.DENY
            else (MessageId(f"{card}:policy"),),
            secret_bindings=(),
            occurred_at=OccurredAt(context.time),
        ),
    )


async def _cards(context: LivedContext) -> tuple[ApprovalRequest, ...]:
    return tuple(
        message.content.request
        for message in await context.store.read(lambda rows: tuple(rows.all(MESSAGE)))
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )


async def _waiting_call(
    context: LivedContext, name: str = "code"
) -> NativeOperationRecord:
    return await context.calls(
        await context.runs(name),
        "file.write",
        {},
        phase=OperationPhase.REQUEST_COMMITTED,
    )


async def test_the_card_names_exactly_what_the_call_needs(
    context: LivedContext,
) -> None:
    call = await _waiting_call(context)

    (card,) = await _asks(context, call, _ONE, _TWO)

    (request,) = await _cards(context)
    assert [
        item for permission in request.permissions for item in permission.requirements
    ] == [_ONE, _TWO]
    held = await context.call(call.operation_id)
    assert held.authorization is not None
    assert held.authorization.request_message_ids == (card,)


async def test_the_same_call_asks_once(context: LivedContext) -> None:
    call = await _waiting_call(context)

    first = await _asks(context, call, _ONE)

    assert await _asks(context, call, _ONE) == first
    assert len(await _cards(context)) == 1


async def test_an_approval_admits_the_call_that_asked(context: LivedContext) -> None:
    call = await _waiting_call(context)
    (card,) = await _asks(context, call, _ONE)

    await _answers(context, card, ApprovalDecision.APPROVE)

    await _needs(context, call, _ONE)


async def test_an_approval_admits_nothing_it_did_not_name(
    context: LivedContext,
) -> None:
    call = await _waiting_call(context)
    (card,) = await _asks(context, call, _ONE)
    await _answers(context, card, ApprovalDecision.APPROVE)

    with pytest.raises(PermissionRequiredError):
        await _needs(context, call, _TWO)


def _binding(owner: ContextId, package: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=PluginBindingPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=owner, package_name=package
        ),
        level=PermissionLevel.READ_WRITE,
    )


@pytest.mark.parametrize(
    "decision",
    (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS, ApprovalDecision.DENY),
)
async def test_an_answer_writes_no_rule_into_the_context(
    context: LivedContext, decision: ApprovalDecision
) -> None:
    call = await _waiting_call(context)
    asked, other = (
        _binding(context.store.context_id, package) for package in ("email", "other")
    )
    (card,) = await _asks(context, call, asked)
    (request,) = await _cards(context)
    assert [
        item for permission in request.permissions for item in permission.requirements
    ] == [asked]

    await _answers(context, card, decision)

    record = await context.store.read(context_record)
    assert record.declarations.permissions.rules == ()
    resolved = resolve_context_permissions(
        ContextLineage(nodes=(record,)),
        (asked, other),
        goal_epoch=record.permission_goal_epoch,
    )
    assert not resolved.permits_effect
    assert resolved.missing == (asked, other)


async def test_an_approval_admits_no_other_call(context: LivedContext) -> None:
    call = await _waiting_call(context)
    (card,) = await _asks(context, call, _ONE)
    await _answers(context, card, ApprovalDecision.APPROVE)
    await _needs(context, call, _ONE)

    other = await _waiting_call(context, "other")

    with pytest.raises(PermissionRequiredError):
        await _needs(context, other, _ONE)


async def test_a_denial_refuses_the_call_and_is_not_asked_again(
    context: LivedContext,
) -> None:
    call = await _waiting_call(context)
    (card,) = await _asks(context, call, _ONE)

    await _answers(context, card, ApprovalDecision.DENY)

    with pytest.raises(PermissionDeniedError):
        await _needs(context, call, _ONE)
    assert len(await _cards(context)) == 1


async def test_a_context_that_never_asks_refuses_and_tells_the_operator_once(
    context: LivedContext,
) -> None:
    call = await _waiting_call(context)

    for _attempt in range(2):
        with pytest.raises(PermissionDeniedError):
            await _needs(context, call, _ONE, approval=ApprovalPolicy.NEVER)

    (request,) = await _cards(context)
    assert not request.waits_for_decision
    assert (await context.call(call.operation_id)).authorization is None


async def test_a_call_whose_code_ended_cannot_ask(context: LivedContext) -> None:
    claim = await context.runs("code")
    call = await context.calls(
        claim, "file.write", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    await context.ends(claim)

    with pytest.raises((PermissionUnavailableError, PermissionDeniedError)):
        await _needs(context, call, _ONE)
    assert await _cards(context) == ()
