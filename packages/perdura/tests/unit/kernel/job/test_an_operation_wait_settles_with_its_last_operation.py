"""An Operation wait settles in the batch that ends its last awaited Operation.

These drive the production syscall terminal Command definitions with the
Context's settlement planner through a closed `CommandDefinitionRegistry`, so
the batch checked here is the batch the Context would commit -- and the
registry's emission policy has admitted every Message in it.

Scenarios:
- WWS-SETTLES-WITH-LAST-OPERATION: an earlier terminal leaves the wait held,
  the last one settles it, and deciding it again derives the same batch.
- WWS-ALREADY-TERMINAL-WAITS-FOR-ADMISSION: an unrelated terminal leaves a wait
  registered over already-terminal Operations unsettled in that batch. The
  registering Step's exit settles it.
"""

from __future__ import annotations

from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import (
    WORK_WAIT_RESOLVED,
    WorkWaitResolved,
    reduce_work_message,
)
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.operation_wait_admission import (
    OPERATION_WAIT_SETTLEMENT_MESSAGE_NAMES,
    plan_operation_terminal_settlement,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import OperationWorkWait
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.definitions import (
    SyscallCommandDependencies,
    syscall_command_definitions,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_FAILED,
    SYSCALL_SUCCEEDED,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)
from pydantic import BaseModel

_WORK_ITEM_ID = WorkItemId("work-1")
_REGISTRATION_ID = MessageId("wait-registered")
_FIRST = OperationId("handle:operation-1")
_SECOND = OperationId("handle:operation-2")
_UNRELATED = OperationId("handle:operation-3")


def _select_operations(state: BaseModel) -> OperationState:
    return ContextState.model_validate(state).operations


def _registry() -> CommandDefinitionRegistry:
    registry = CommandDefinitionRegistry()
    for definition in syscall_command_definitions(
        SyscallCommandDependencies(
            state_selector=_select_operations,
            active_origin_validator=lambda command, state: True,
            visible_plugin_validator=lambda name, run_id, state: True,
            message_definitions=context_message_registry(),
            terminal_settlement_planner=plan_operation_terminal_settlement,
            terminal_settlement_message_names=frozenset(
                OPERATION_WAIT_SETTLEMENT_MESSAGE_NAMES
            ),
        )
    ):
        registry.register(definition)
    registry.close()
    return registry


def _commit(
    registry: CommandDefinitionRegistry,
    state: ContextState,
    command: Command,
) -> tuple[ContextState, tuple[Message, ...]]:
    messages = registry.decide(command, state)
    operations = state.operations
    work = state.work
    for message in messages:
        if str(message.meta.name).startswith("syscall."):
            operations = reduce_syscall_message(operations, message)
        elif message.meta.name != CONTEXT_CHANGED:
            work = reduce_work_message(work, message)
    return state.model_copy(update={"operations": operations, "work": work}), messages


def _executing(
    registry: CommandDefinitionRegistry,
    state: ContextState,
    operation_id: OperationId,
) -> ContextState:
    requested, _ = _commit(
        registry,
        state,
        Command(
            command_id=CommandId(f"request:{operation_id}"),
            name=RECORD_SYSCALL_REQUEST,
            data=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=operation_id,
                context_id=CONTEXT_ID,
                run_id=RUN_ID,
                origin=StepOperationOrigin(step_id=STEP_ID),
                request=SyscallRequest(
                    name=SyscallName("web.download"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                ),
                message_id=MessageId(f"requested:{operation_id}"),
                occurred_at=OccurredAt(1.0),
                deadline_at=None,
            ),
        ),
    )
    executing, _ = _commit(
        registry,
        requested,
        Command(
            command_id=CommandId(f"execution:{operation_id}"),
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=MessageId(f"executing:{operation_id}"),
                occurred_at=OccurredAt(1.5),
            ),
        ),
    )
    return executing


def _succeed(operation_id: OperationId, *, at: float) -> Command:
    return Command(
        command_id=CommandId(f"success:{operation_id}"),
        name=RECORD_SYSCALL_SUCCESS,
        data=RecordSyscallSuccess(
            operation_id=operation_id,
            result=SyscallResult(value={"ok": True}),
            message_id=MessageId(f"succeeded:{operation_id}"),
            occurred_at=OccurredAt(at),
        ),
    )


def _fail(operation_id: OperationId, *, at: float) -> Command:
    return Command(
        command_id=CommandId(f"failure:{operation_id}"),
        name=RECORD_SYSCALL_FAILURE,
        data=RecordSyscallFailure(
            operation_id=operation_id,
            error=SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("transfer_failed"),
                developer=DeveloperDiagnostic(summary="The transfer failed"),
                agent_sentence="The transfer failed",
                details={},
            ),
            message_id=MessageId(f"failed:{operation_id}"),
            occurred_at=OccurredAt(at),
        ),
    )


def _held_over(
    state: ContextState,
    operation_ids: tuple[OperationId, ...],
) -> ContextState:
    work = WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_WORK_ITEM_ID,
                context_id=CONTEXT_ID,
                goal="download both reports",
                phase=WorkPhase.ACTIVE,
                origin=WorkItemOrigin.AGENT,
                active_wait=WorkWaitRegistration(
                    run_id=RUN_ID,
                    registration_id=_REGISTRATION_ID,
                    wait=OperationWorkWait(operation_ids=operation_ids),
                ),
            ),
        )
    )
    return state.model_copy(update={"work": work})


def _names(messages: tuple[Message, ...]) -> list[str]:
    return [str(message.meta.name) for message in messages]


def test_the_last_awaited_operation_settles_the_wait_in_its_own_batch() -> None:
    registry = _registry()
    state = state_with_active_step()
    for operation_id in (_FIRST, _SECOND):
        state = _executing(registry, state, operation_id)
    state = _held_over(state, (_FIRST, _SECOND))

    state, first_batch = _commit(registry, state, _succeed(_FIRST, at=2.0))
    assert _names(first_batch) == [str(SYSCALL_SUCCEEDED)]
    assert state.work.require(_WORK_ITEM_ID).active_wait is not None

    state, last_batch = _commit(registry, state, _fail(_SECOND, at=3.0))
    assert _names(last_batch) == [
        str(SYSCALL_FAILED),
        str(WORK_WAIT_RESOLVED),
        str(CONTEXT_CHANGED),
    ]
    resolved = last_batch[1].data
    assert isinstance(resolved, WorkWaitResolved)
    assert resolved.registration_id == _REGISTRATION_ID
    assert resolved.resolution_ids == (
        MessageId(f"succeeded:{_FIRST}"),
        MessageId(f"failed:{_SECOND}"),
    )
    assert last_batch[1].meta.at == OccurredAt(3.0)
    settled = state.work.require(_WORK_ITEM_ID)
    assert settled.active_wait is None
    assert settled.phase is WorkPhase.ACTIVE


def test_the_same_terminal_decides_the_same_settlement_again() -> None:
    registry = _registry()
    state = _held_over(
        _executing(registry, state_with_active_step(), _FIRST), (_FIRST,)
    )

    first = registry.decide(_succeed(_FIRST, at=2.0), state)
    second = registry.decide(_succeed(_FIRST, at=2.0), state)

    assert first == second


def test_a_terminal_leaves_a_wait_over_already_terminal_operations_to_admission() -> (
    None
):
    registry = _registry()
    state = state_with_active_step()
    for operation_id in (_FIRST, _UNRELATED):
        state = _executing(registry, state, operation_id)
    state, _ = _commit(registry, state, _succeed(_FIRST, at=2.0))
    state = _held_over(state, (_FIRST,))

    state, batch = _commit(registry, state, _succeed(_UNRELATED, at=3.0))

    assert _names(batch) == [str(SYSCALL_SUCCEEDED)]
    assert state.work.require(_WORK_ITEM_ID).active_wait is not None
