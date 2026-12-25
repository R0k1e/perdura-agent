"""A durable effect can request authority in its actual suspended goal."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    communication_services,
    open_code_call_context,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationPhase,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
)
from perdura.infra.runtime.execution.run_interaction_operations import (
    RunInteractionOperations,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_inference import inference_of_code
from perdura.kernel.context.operation_source import CodeRunOperationSource
from perdura.kernel.context.rows import MESSAGE, context_of
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.messages import SYSCALL_AUTHORIZATION_NOTED
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OperationId,
)

pytestmark = pytest.mark.anyio

_TOOL = "communication.channel.send"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


def _leaving() -> PermissionRequirement:
    return PermissionRequirement(
        object=ExecutionEnvironmentPermissionObject(
            instance_id=InstanceId("local"),
            context_id=ContextId("external"),
            boundary=ExecutionEnvironmentBoundary.HOST,
            principal_identity="operator",
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _in_sandbox() -> PermissionRequirement:
    return PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=InstanceId("local"), context_id=ContextId("external")
        ),
        level=PermissionLevel.READ,
    )


def _external(path: str = "/srv/external-target.txt") -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
        ),
        level=PermissionLevel.READ_WRITE,
    )


async def _held_call(
    context: CodeCallContext,
) -> tuple[OperationId, RunOwnedOperationExecutor]:
    """A call of code that is recorded and has not started its effect."""

    call = await context.records_call(_TOOL)
    return call.operation_id, context.executor(call)


async def _require(
    context: CodeCallContext,
    executor: RunOwnedOperationExecutor,
    *requirements: PermissionRequirement,
    reason: str,
) -> None:
    async with context.coordinator.hold():
        await executor.require_permissions(requirements, reason=reason)


async def _cards(context: CodeCallContext) -> tuple[PostedCommunicationMessage, ...]:
    return tuple(
        message
        for message in await context.rows(lambda rows: rows.all(MESSAGE))
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )


async def test_a_call_in_flight_asks_and_its_operation_is_not_noted(
    context: CodeCallContext,
) -> None:
    call = await context.records_call(_TOOL, phase=OperationPhase.EXECUTING)
    executor = context.executor(call)
    with pytest.raises(PermissionRequiredError) as refused:
        await _require(context, executor, _leaving(), reason="Continue the held effect")
    (card,) = await _cards(context)
    assert refused.value.request_message_ids == (card.message_id,)
    assert card.content.in_flight_operation_id == call.operation_id
    assert card.code_run_id == str(context.claim.code_run_id)
    held = await context.held.call(call.operation_id)
    assert held.phase is OperationPhase.EXECUTING
    assert held.authorization is None
    note_id = derive_message_id(context.commands[-1].command_id, 1)
    assert await context.held.get_message(context.context_id, note_id) is None


async def test_a_request_that_has_not_started_records_the_card_and_the_wait_together(
    context: CodeCallContext,
) -> None:
    call, executor = await _held_call(context)
    with pytest.raises(PermissionRequiredError) as refused:
        await _require(context, executor, _leaving(), reason="Continue the held effect")
    noted = await context.held.call(call)
    (admit,) = [
        command
        for command in context.commands
        if command.name == ADMIT_PERMISSION_APPROVAL
    ]
    card_id = derive_message_id(admit.command_id, 0)
    note_id = derive_message_id(admit.command_id, 1)
    assert noted.phase is OperationPhase.REQUEST_COMMITTED
    assert noted.authorization is not None
    assert noted.authorization.state is OperationAuthorizationState.AWAITING
    assert noted.authorization.request_message_ids == (card_id,)
    assert noted.authorization.request_message_ids == refused.value.request_message_ids
    note = await context.held.message(context.context_id, note_id)
    assert note.meta.name == SYSCALL_AUTHORIZATION_NOTED


async def test_non_interactive_in_sandbox_effect_does_not_need_card_admission(
    context: CodeCallContext,
) -> None:
    call, executor = await _held_call(context)

    def unattended(tx) -> None:
        admission = inference_of_code(tx, context.claim.code_run_id)
        tx.put(
            admission.model_copy(
                update={"interaction_mode": RunInteractionMode.NON_INTERACTIVE}
            )
        )

    await context.held.store.step(unattended)
    await _require(context, executor, _in_sandbox(), reason="Already inside")
    assert await _cards(context) == ()
    assert context.commands == []
    context.approval = ApprovalPolicy.NEVER
    with pytest.raises(PermissionDeniedError):
        await _require(context, executor, _leaving(), reason="A never policy")
    (card,) = await _cards(context)
    assert not card.content.request.waits_for_decision
    assert (await context.held.call(call)).authorization is None


async def test_non_interactive_refusal_says_nobody_can_be_asked_and_how_to_authorize(
    context: CodeCallContext,
) -> None:
    call = await context.records_call(_TOOL)
    executor = context.executor(call, services=communication_services(context))
    goal_epoch = await context.rows(lambda rows: context_of(rows).permission_goal_epoch)

    def unattended(tx) -> None:
        admission = inference_of_code(tx, context.claim.code_run_id)
        tx.put(
            admission.model_copy(
                update={"interaction_mode": RunInteractionMode.NON_INTERACTIVE}
            )
        )

    await context.held.store.step(unattended)
    interactions = _admitted_interactions(
        context, executor, goal_epoch=goal_epoch, operation_id=call.operation_id
    )
    with pytest.raises(PermissionUnavailableError) as refused:
        async with context.coordinator.hold():
            await interactions.require_permissions(
                (_leaving(),), reason="Run outside sandbox"
            )
    assert refused.value.reason is PermissionUnavailableReason.NON_INTERACTIVE
    sentence = refused.value.agent_sentence
    assert "nobody can be asked" in sentence
    assert "beforehand" in sentence
    assert await _cards(context) == ()


def _admitted_interactions(
    context: CodeCallContext,
    executor: RunOwnedOperationExecutor,
    *,
    goal_epoch: int,
    operation_id: OperationId,
) -> RunInteractionOperations:
    """The interactions of a call, with the source it was admitted with."""

    source = CodeRunOperationSource(
        context_id=context.context_id,
        claim_message_id=context.claim.claim_id,
        operation_id=operation_id,
        goal_epoch=goal_epoch,
    )
    services = executor.services
    return RunInteractionOperations(
        executor,
        source,
        RunCommunicationOperations(
            executor,
            services.filesystem_projection,
            services.im_admission,
            source,
        ),
        services.interaction_support,
        services.live_permissions,
        services.requester_targets,
    )


@pytest.mark.parametrize("stop", ("goal_epoch", "cancel", "paused", "forged_operation"))
async def test_stopped_expired_or_forged_source_cannot_mint_a_card(
    context: CodeCallContext, stop: str
) -> None:
    call = await context.records_call(_TOOL)
    executor = context.executor(call, services=communication_services(context))
    goal_epoch = await context.rows(lambda rows: context_of(rows).permission_goal_epoch)
    operation_id = call.operation_id
    if stop == "goal_epoch":

        def another_goal(tx) -> None:
            tx.put(
                context_of(tx).model_copy(
                    update={"permission_goal_epoch": goal_epoch + 1}
                )
            )

        await context.held.store.step(another_goal)
    elif stop == "cancel":
        await context.held.stops()
    elif stop == "paused":
        await context.held.pauses()
    else:
        operation_id = OperationId("unheld-operation")
    interactions = _admitted_interactions(
        context, executor, goal_epoch=goal_epoch, operation_id=operation_id
    )
    with pytest.raises(PermissionUnavailableError) as refused:
        async with context.coordinator.hold():
            await interactions.require_permissions(
                (_leaving(),), reason="Refuse invalid origin"
            )
    assert refused.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
    assert refused.value.requirements == (_leaving(),)
    assert await _cards(context) == ()


async def test_a_second_operation_keeps_its_own_card_across_restart(
    context: CodeCallContext, tmp_path: Path
) -> None:
    first_call, first_executor = await _held_call(context)
    with pytest.raises(PermissionRequiredError) as first:
        await _require(
            context, first_executor, _external(), reason="Use the external file"
        )
    card_id: MessageId = first.value.request_message_ids[0]
    held = await context.held.call(first_call)
    assert held.authorization.request_message_ids == (card_id,)
    second, executor = await _held_call(context)
    with pytest.raises(PermissionRequiredError) as refused:
        await _require(context, executor, _external(), reason="Use the external file")
    (own_card,) = refused.value.request_message_ids
    assert own_card != card_id
    noted = await context.held.call(second)
    assert noted.phase is OperationPhase.REQUEST_COMMITTED
    assert noted.authorization is not None
    assert noted.authorization.state is OperationAuthorizationState.AWAITING
    assert noted.authorization.request_message_ids == (own_card,)
    assert len(await _cards(context)) == 2
    context.held = await context.held.reopened(tmp_path / "domain.db")
    restored = await context.held.call(second)
    assert restored.authorization.request_message_ids == (own_card,)
    executor = context.executor(restored)
    committed = len(context.commands)
    with pytest.raises(PermissionRequiredError) as retried:
        await _require(context, executor, _external(), reason="Use the external file")
    assert retried.value.request_message_ids == (own_card,)
    assert len(context.commands) == committed
    assert len(await _cards(context)) == 2


async def test_a_mixed_retained_and_new_vector_links_both_cards_of_its_call(
    context: CodeCallContext,
) -> None:
    retained_requirement = _external()
    added = _external("/srv/other-target.txt")
    call, executor = await _held_call(context)
    with pytest.raises(PermissionRequiredError) as first:
        await _require(
            context,
            executor,
            retained_requirement,
            reason="Use the external file",
        )
    retained = first.value.request_message_ids[0]
    with pytest.raises(PermissionRequiredError) as refused:
        await _require(
            context,
            executor,
            retained_requirement,
            added,
            reason="Use both external files",
        )
    fresh = next(
        identity
        for identity in refused.value.request_message_ids
        if identity != retained
    )
    noted = await context.held.call(call)
    assert noted.authorization is not None
    assert noted.authorization.request_message_ids == (retained, fresh)
    assert refused.value.request_message_ids == (retained, fresh)
    assert len(await _cards(context)) == 2
    committed = len(context.commands)
    with pytest.raises(PermissionRequiredError) as retried:
        await _require(
            context,
            executor,
            retained_requirement,
            added,
            reason="Use both external files",
        )
    assert retried.value.request_message_ids == (retained, fresh)
    assert len(context.commands) == committed
