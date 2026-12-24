"""A durable effect can request authority in its actual suspended goal."""

from dataclasses import replace

import pytest
from helpers.native_run_communication import families
from helpers.python_values import InMemoryPythonValueRepository
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SandboxSyscallRequest,
    StepOperationOrigin,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalTermination,
    InteractionIntent,
)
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
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    RecordedSandboxSyscallDispatcher,
    step_operation_origin,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import (
    context_message_definitions,
    validate_context_post_source,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.syscall.messages import SYSCALL_AUTHORIZATION_NOTED
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _suspended_effect(tmp_path):
    context, communication, interactions = families(tmp_path)
    run = run_by_id(context.state, context.run_id)
    step = context.state.step(context.step_id)
    operation = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId("held-shell-operation"),
        context_id=context.context_id,
        run_id=context.run_id,
        origin=StepOperationOrigin(step_id=context.step_id),
        request=SyscallRequest(
            name=SyscallName("shell.spawn"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("held-shell-request"),
        deadline_at=None,
        requested_at=context.clock(),
        phase=OperationPhase.EXECUTING,
    )
    context.state = context.state.with_execution(
        run.model_copy(update={"phase": RunPhase.WAITING}),
        step.model_copy(
            update={
                "terminal_message_id": MessageId("source-step-ended"),
                "terminal_at": context.clock(),
                "terminal": StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
            }
        ),
    ).model_copy(
        update={
            "operations": OperationState(
                operations=(*context.state.operations.operations, operation)
            ),
        }
    )
    origin = OperationCommunicationOrigin(
        context_id=context.context_id,
        run_id=context.run_id,
        step_id=context.step_id,
        operation_id=operation.operation_id,
        goal_epoch=run.permission_goal_epoch,
    )
    communication = replace(communication, operation_origin=origin)
    return context, replace(interactions, communication=communication), operation


def _leaving():
    return PermissionRequirement(
        object=ExecutionEnvironmentPermissionObject(
            instance_id=InstanceId("local"),
            context_id=ContextId("external"),
            boundary=ExecutionEnvironmentBoundary.HOST,
            principal_identity="operator",
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _in_sandbox():
    return PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=InstanceId("local"), context_id=ContextId("external")
        ),
        level=PermissionLevel.READ,
    )


def _approval(context, approval: ApprovalPolicy) -> None:
    run = run_by_id(context.state, context.run_id)
    context.state = context.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(
                            update={"approval": approval}
                        )
                    }
                )
            }
        )
    )


@pytest.mark.anyio
async def test_waiting_run_and_terminal_step_retain_exact_live_operation_admission(
    tmp_path,
):
    context, interactions, operation = _suspended_effect(tmp_path)
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (_leaving(),), reason="Continue the held effect"
        )
    card = context.state.communication.posted_message(
        refused.value.request_message_ids[0]
    )
    assert isinstance(card.content, InteractionRequestContent)
    assert isinstance(card.origin, OperationCommunicationOrigin)
    assert card.origin.operation_id == operation.operation_id
    assert card.origin.step_id == context.step_id
    assert run_by_id(context.state, context.run_id).phase is RunPhase.WAITING
    assert context.state.active_step(context.run_id) is None
    held = context.state.operations.require(operation.operation_id)
    assert held.phase is OperationPhase.EXECUTING
    assert held.authorization is None
    assert all(
        message.meta.name != SYSCALL_AUTHORIZATION_NOTED for message in context.messages
    )


@pytest.mark.anyio
async def test_a_request_that_has_not_started_records_the_card_and_the_wait_together(
    tmp_path,
):
    context, interactions, operation = _suspended_effect(tmp_path)
    waiting = operation.model_copy(update={"phase": OperationPhase.REQUEST_COMMITTED})
    context.state = context.state.model_copy(
        update={
            "operations": OperationState(
                operations=tuple(
                    waiting if item.operation_id == operation.operation_id else item
                    for item in context.state.operations.operations
                )
            )
        }
    )
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (_leaving(),), reason="Continue the held effect"
        )
    noted = context.state.operations.require(operation.operation_id)
    admits = [
        command
        for command in context.commands
        if command.name == ADMIT_PERMISSION_APPROVAL
    ]
    assert len(admits) == 1
    card_id = derive_message_id(admits[0].command_id, 0)
    note_id = derive_message_id(admits[0].command_id, 1)
    assert noted.phase is OperationPhase.REQUEST_COMMITTED
    assert noted.authorization is not None
    assert noted.authorization.state is OperationAuthorizationState.AWAITING
    assert noted.authorization.request_message_ids == (card_id,)
    assert noted.authorization.request_message_ids == refused.value.request_message_ids
    assert any(
        message.meta.id == note_id and message.meta.name == SYSCALL_AUTHORIZATION_NOTED
        for message in context.messages
    )


@pytest.mark.anyio
async def test_non_interactive_in_sandbox_effect_does_not_need_card_admission(
    tmp_path,
):
    context, interactions, _operation = _suspended_effect(tmp_path)
    run = run_by_id(context.state, context.run_id)
    context.state = context.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(
                            update={
                                "interaction_mode": RunInteractionMode.NON_INTERACTIVE
                            }
                        ),
                    }
                ),
            }
        )
    )
    before = context.state.communication
    await interactions.require_permissions(
        (_in_sandbox(),), reason="Already inside the sandbox"
    )
    assert context.state.communication == before
    _approval(context, ApprovalPolicy.NEVER)
    before = context.state.communication
    with pytest.raises(PermissionDeniedError):
        await interactions.require_permissions(
            (_leaving(),), reason="A never policy does not ask"
        )
    [card] = [
        item
        for item in context.state.communication.all_messages()
        if item not in before.all_messages()
        and isinstance(item.content, InteractionRequestContent)
    ]
    assert isinstance(card.content.request, ApprovalRequest)
    assert not card.content.request.waits_for_decision
    assert (
        context.state.operations.require(_operation.operation_id).authorization is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stop", ("goal_epoch", "cancel", "paused", "forged_operation", "ordinary_step")
)
async def test_stopped_expired_or_forged_source_cannot_mint_a_card(tmp_path, stop):
    context, interactions, _operation = _suspended_effect(tmp_path)
    if stop == "goal_epoch":
        context.state = context.state.model_copy(
            update={
                "record": context.state.record.model_copy(
                    update={
                        "permission_goal_epoch": context.state.record.permission_goal_epoch
                        + 1
                    }
                )
            }
        )
    elif stop == "cancel":
        context.state = context.state.model_copy(
            update={
                "record": context.state.record.model_copy(
                    update={
                        "control_action": ContextControlAction.CANCEL,
                        "control_execution_id": context.run_id,
                    }
                )
            }
        )
    elif stop == "paused":
        context.state = context.state.model_copy(
            update={"record": context.state.record.model_copy(update={"paused": True})}
        )
    elif stop == "forged_operation":
        origin = interactions.communication.operation_origin
        assert origin is not None
        interactions = replace(
            interactions,
            communication=replace(
                interactions.communication,
                operation_origin=origin.model_copy(
                    update={"operation_id": OperationId("unheld-operation")}
                ),
            ),
        )
    else:
        interactions = replace(
            interactions,
            communication=replace(interactions.communication, operation_origin=None),
        )
    expected = (
        ContextCommandRefused if stop == "ordinary_step" else PermissionUnavailableError
    )
    before = context.state.communication
    with pytest.raises(expected) as refused:
        await interactions.require_permissions(
            (_leaving(),), reason="Refuse invalid origin"
        )
    if isinstance(refused.value, PermissionUnavailableError):
        assert refused.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
        assert refused.value.requirements == (_leaving(),)
    assert context.state.communication == before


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


def _commit(context, operation: OperationRecord) -> OperationRecord:
    waiting = operation.model_copy(update={"phase": OperationPhase.REQUEST_COMMITTED})
    _put(context, waiting)
    return waiting


def _plant(context, operation: OperationRecord, operation_id: str) -> OperationRecord:
    planted = operation.model_copy(
        update={
            "operation_id": OperationId(operation_id),
            "phase": OperationPhase.REQUEST_COMMITTED,
            "request_message_id": MessageId(f"{operation_id}-request"),
            "authorization": None,
        }
    )
    _put(context, planted)
    return planted


def _put(context, operation: OperationRecord) -> None:
    kept = tuple(
        item
        for item in context.state.operations.operations
        if item.operation_id != operation.operation_id
    )
    context.state = context.state.model_copy(
        update={"operations": OperationState(operations=(*kept, operation))}
    )


def _aim(context, interactions, operation: OperationRecord):
    run = run_by_id(context.state, context.run_id)
    origin = OperationCommunicationOrigin(
        context_id=context.context_id,
        run_id=context.run_id,
        step_id=context.step_id,
        operation_id=operation.operation_id,
        goal_epoch=run.permission_goal_epoch,
    )
    return replace(
        interactions,
        communication=replace(interactions.communication, operation_origin=origin),
    )


def _ready(tmp_path):
    context, interactions, operation = _suspended_effect(tmp_path)
    waiting = _commit(context, operation)
    return context, _aim(context, interactions, waiting), waiting


def _notes(context) -> tuple:
    return tuple(
        message
        for message in context.messages
        if message.meta.name == SYSCALL_AUTHORIZATION_NOTED
    )


def _cards(messages) -> tuple:
    return tuple(
        message
        for message in messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )


def _fold(state, messages):
    reducers = {item.name: item.reducer for item in context_message_definitions()}
    current = state
    for message in messages:
        current = reducers[message.meta.name](current, message)
    return current


class _FamilyAccess:
    def __init__(self, context) -> None:
        self._context = context

    async def load_history(self, context_id: ContextId) -> None:
        """This Context always holds its history."""

    def resident_state(self, context_id):
        assert context_id == self._context.context_id
        return self._context.state

    async def submit(self, context_id, command, *, deadline):
        del deadline
        assert context_id == self._context.context_id
        return await self._context.submit(command)

    def subscribe(self, context_id):
        raise AssertionError(context_id)


class _Once:
    def __init__(self) -> None:
        self.calls: list[OperationId] = []

    async def execute(
        self,
        request,
        *,
        operation_id,
        origin,
        step_id,
        deadline,
        step_index=None,
    ):
        del request, origin, step_id, deadline, step_index
        self.calls.append(operation_id)
        return RecordedSyscallSuccess(result=SyscallResult(value={"ran": True}))


def _dispatcher(context, effect: _Once) -> RecordedSandboxSyscallDispatcher:
    return RecordedSandboxSyscallDispatcher(
        approval_grants=HostApprovalGrants(),
        context_id=context.context_id,
        run_id=context.run_id,
        access=_FamilyAccess(context),
        executor=effect,
        argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
        visible_tool_owner=lambda _tool_name: PluginName("primitives"),
        result_authority=lambda _tool_name: MessageAuthority.RUNTIME,
        hook_registry=RuntimeHookRegistry(),
        clock=context.clock,
        origin_resolver=step_operation_origin,
        value_repository=InMemoryPythonValueRepository(),
    )


def _dispatch_request(context, operation_id: OperationId) -> SandboxSyscallRequest:
    stored = context.state.operations.require(operation_id)
    return SandboxSyscallRequest(
        operation_id=stored.operation_id,
        step_id=context.step_id,
        deadline_at=OccurredAt(30),
        name=stored.request.name,
        tool_name=stored.request.tool_name,
        arguments=stored.request.arguments,
    )


async def _answer(
    context,
    request_id: MessageId,
    *,
    decision: ApprovalDecision = ApprovalDecision.APPROVE,
    termination: ApprovalTermination | None = None,
) -> None:
    command_id = CommandId(f"answer:{request_id}")
    card = context.state.communication.posted_message(request_id)
    await context.submit(
        Command(
            command_id=command_id,
            name=RESOLVE_INTERACTION,
            data=ResolveInteraction(
                context_id=context.context_id,
                run_id=context.run_id,
                channel_id=card.channel_id,
                sender_endpoint_id=dashboard_endpoint_id(context.context_id),
                request_message_id=request_id,
                response_message_id=derive_message_id(command_id, 0),
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=decision,
                    termination=termination,
                ),
                policy_message_ids=(),
                secret_bindings=(),
                occurred_at=context.clock(),
            ),
        )
    )


@pytest.mark.anyio
async def test_a_fully_retained_second_operation_links_every_card_across_restart(
    tmp_path,
):
    context, interactions, operation = _ready(tmp_path)
    with pytest.raises(PermissionRequiredError) as first:
        await interactions.require_permissions(
            (_external(),), reason="Use the external file"
        )
    card_id = first.value.request_message_ids[0]
    assert context.state.operations.require(
        operation.operation_id
    ).authorization.request_message_ids == (card_id,)
    second = _plant(context, operation, "second-held-operation")
    interactions = _aim(context, interactions, second)
    before = context.state.model_copy(deep=True)
    prior = len(context.messages)
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (_external(),), reason="Use the external file"
        )
    noted = context.state.operations.require(second.operation_id)
    assert noted.phase is OperationPhase.REQUEST_COMMITTED
    assert noted.authorization is not None
    assert noted.authorization.state is OperationAuthorizationState.AWAITING
    assert noted.authorization.request_message_ids == (card_id,)
    assert refused.value.request_message_ids == (card_id,)
    assert len(_cards(context.state.communication.all_messages())) == 1
    produced = tuple(context.messages[prior:])
    assert any(message.meta.name == SYSCALL_AUTHORIZATION_NOTED for message in produced)
    restored = _fold(before, produced)
    assert restored.operations.require(
        second.operation_id
    ).authorization.request_message_ids == (card_id,)
    context.state = before.model_copy(deep=True)
    assert context.state.operations.require(second.operation_id).authorization is None
    with pytest.raises(PermissionRequiredError) as retried:
        await interactions.require_permissions(
            (_external(),), reason="Use the external file"
        )
    assert retried.value.request_message_ids == (card_id,)
    assert context.state.operations.require(
        second.operation_id
    ).authorization.request_message_ids == (card_id,)
    assert len(_cards(context.state.communication.all_messages())) == 1
    durable = _notes(context)
    with pytest.raises(PermissionRequiredError):
        await interactions.require_permissions(
            (_external(),), reason="Use the external file"
        )
    assert _notes(context) == durable
    assert len(_cards(context.state.communication.all_messages())) == 1


@pytest.mark.anyio
async def test_a_mixed_retained_and_new_vector_links_both_cards(tmp_path):
    context, interactions, operation = _ready(tmp_path)
    retained_requirement = _external()
    added = _external("/srv/other-target.txt")
    with pytest.raises(PermissionRequiredError) as first:
        await interactions.require_permissions(
            (retained_requirement,), reason="Use the external file"
        )
    retained = first.value.request_message_ids[0]
    second = _plant(context, operation, "mixed-held-operation")
    interactions = _aim(context, interactions, second)
    before = context.state.model_copy(deep=True)
    prior = len(context.messages)
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (retained_requirement, added), reason="Use both external files"
        )
    fresh = next(
        identity
        for identity in refused.value.request_message_ids
        if identity != retained
    )
    noted = context.state.operations.require(second.operation_id)
    assert noted.authorization is not None
    assert noted.authorization.request_message_ids == (retained, fresh)
    assert refused.value.request_message_ids == (retained, fresh)
    assert len(_cards(context.state.communication.all_messages())) == 2
    produced = tuple(context.messages[prior:])
    restored = _fold(before, produced)
    assert restored.operations.require(
        second.operation_id
    ).authorization.request_message_ids == (retained, fresh)
    assert len(_cards(restored.communication.all_messages())) == 2
    context.state = before.model_copy(deep=True)
    assert context.state.operations.require(second.operation_id).authorization is None
    with pytest.raises(PermissionRequiredError) as retried:
        await interactions.require_permissions(
            (retained_requirement, added), reason="Use both external files"
        )
    assert retried.value.request_message_ids == (retained, fresh)
    assert context.state.operations.require(
        second.operation_id
    ).authorization.request_message_ids == (retained, fresh)


@pytest.mark.anyio
async def test_distinct_linked_operations_run_once_and_a_duplicate_does_not(tmp_path):
    context, interactions, operation = _ready(tmp_path)
    with pytest.raises(PermissionRequiredError) as first:
        await interactions.require_permissions(
            (_external(),), reason="Use the external file"
        )
    card_id = first.value.request_message_ids[0]
    second = _plant(context, operation, "second-held-operation")
    interactions = _aim(context, interactions, second)
    with pytest.raises(PermissionRequiredError):
        await interactions.require_permissions(
            (_external(),), reason="Use the external file"
        )
    assert context.state.operations.require(
        second.operation_id
    ).authorization.request_message_ids == (card_id,)
    effect = _Once()
    dispatch = _dispatcher(context, effect)
    duplicate = await dispatch(_dispatch_request(context, operation.operation_id))
    assert isinstance(duplicate.outcome, RecordedSyscallOutcomeUnknown)
    assert effect.calls == []
    await _answer(context, card_id)
    run = run_by_id(context.state, context.run_id)
    context.state = context.state.with_execution(
        run.model_copy(update={"phase": RunPhase.RUNNING})
    )
    for held in (operation, second):
        await dispatch.continue_pre_effect_authorization(held.operation_id)
    assert effect.calls == [operation.operation_id, second.operation_id]
    for held in (operation, second):
        await dispatch.continue_pre_effect_authorization(held.operation_id)
    assert effect.calls == [operation.operation_id, second.operation_id]
    again = await dispatch(_dispatch_request(context, operation.operation_id))
    assert isinstance(again.outcome, RecordedSyscallSuccess)
    assert effect.calls == [operation.operation_id, second.operation_id]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("termination", "outcome", "code"),
    (
        (ApprovalTermination.DENY, OperationOutcome.FAILED, "authorization_denied"),
        (
            ApprovalTermination.KEEP_BLOCKED,
            OperationOutcome.FAILED,
            "authorization_kept_blocked",
        ),
        (
            ApprovalTermination.CANCEL,
            OperationOutcome.CANCELLED,
            "authorization_cancelled",
        ),
        (None, OperationOutcome.FAILED, "authorization_denied"),
    ),
)
async def test_a_recorded_denial_settles_as_its_own_termination(
    tmp_path,
    termination: ApprovalTermination | None,
    outcome: OperationOutcome,
    code: str,
) -> None:
    """Deny, Keep blocked, and Cancel are different endings of one wait."""

    context, interactions, operation = _ready(tmp_path)
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (_external(),), reason="Use the external file"
        )
    effect = _Once()
    dispatch = _dispatcher(context, effect)
    await _answer(
        context,
        refused.value.request_message_ids[0],
        decision=ApprovalDecision.DENY,
        termination=termination,
    )
    run = run_by_id(context.state, context.run_id)
    context.state = context.state.with_execution(
        run.model_copy(update={"phase": RunPhase.RUNNING})
    )
    await dispatch.continue_pre_effect_authorization(operation.operation_id)
    settled = context.state.operations.require(operation.operation_id)
    assert effect.calls == []
    assert settled.phase is OperationPhase.SETTLED
    assert settled.outcome is outcome
    assert settled.error is not None
    assert settled.error.code == SyscallErrorCode(code)
    assert (settled.outcome is OperationOutcome.CANCELLED) is (
        termination is ApprovalTermination.CANCEL
    )


@pytest.mark.parametrize(
    "phase", [OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING]
)
@pytest.mark.parametrize(
    "grant", [OperationAuthorizationState.AWAITING, OperationAuthorizationState.GRANTED]
)
def test_recovered_communication_requires_a_granted_executing_original_operation(
    tmp_path, phase, grant
):
    context, interactions, operation = _suspended_effect(tmp_path)
    resumed = operation.model_copy(
        update={
            "phase": phase,
            "request": operation.request.model_copy(
                update={"name": SyscallName("communication.channel.send")}
            ),
            "authorization": OperationAuthorization(
                state=grant,
                request_message_ids=(MessageId("operator-card"),),
                goal_epoch=context.state.record.permission_goal_epoch,
            ),
        }
    )
    context.state = context.state.model_copy(
        update={"operations": OperationState(operations=(resumed,))}
    )
    command = PostCommunicationMessage(
        channel_id=ChannelId("existing-channel"),
        sender_endpoint_id=run_by_id(
            context.state, context.run_id
        ).responsible_endpoint_id,
        content=TextMessageContent(
            kind=MessageContentKind.TEXT, text="One recorded effect"
        ),
        attachments=(),
        message_id=MessageId("effect-message"),
        occurred_at=context.clock(),
        reply_to=None,
        origin=interactions.communication.origin,
    )
    if (
        phase is OperationPhase.EXECUTING
        and grant is OperationAuthorizationState.GRANTED
    ):
        validate_context_post_source(command, context.state)
    else:
        with pytest.raises(ContextCommandRefused):
            validate_context_post_source(command, context.state)
    assert context.state.step(context.step_id).terminal is not None
    assert context.messages == []
