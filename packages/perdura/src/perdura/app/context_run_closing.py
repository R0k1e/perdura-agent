"""Settle a closing Context: cancel its Runs and close every open descendant.

This is the one cascade authority. It runs again on every log advance and at
Host start, under the admission hold, and each request it submits has an
identity derived from the closing Context's revision, so a retry or restart
submits the same Commands.
"""

from collections.abc import Awaitable, Callable
from typing import Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import CallOutcome, call_outcome_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_close_completion import ContextCloseCommandPort
from perdura.app.context_runtime_queries import ContextQuestions
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import active_inference
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.kernel.syscall.operation_rows import calls_left_by_code
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    RuntimeComponentId,
)


class ClosingRunExecution(Protocol):
    async def start(self, context_id: ContextId) -> None: ...


def cascade_close_command_id(
    parent_id: ContextId, closing_revision: int, descendant_id: ContextId
) -> CommandId:
    """Identity of the close Command the cascade submits for one descendant."""

    return CommandId(
        derive_intent_digest(
            "context.close.cascade",
            str(parent_id),
            str(closing_revision),
            str(descendant_id),
        )
    )


def _active(rows: ContextRows) -> InferenceAdmission | None:
    return active_inference(rows)


class ContextRunClosing:
    def __init__(
        self,
        *,
        contexts: ContextQuestions,
        directory: Callable[[], ContextDirectory],
        commands: ContextCloseCommandPort,
        coordinator: ContextAdmissionCoordinator,
        execution: ClosingRunExecution,
        deadline: Callable[[], LocalDeadline],
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._contexts = contexts
        self._directory = directory
        self._commands = commands
        self._coordinator = coordinator
        self._execution = execution
        self._deadline = deadline
        self._clock = clock

    async def __call__(self, context_id: ContextId) -> None:
        async with self._coordinator.hold():
            state = await self._contexts.now(context_id)
            if state.record.lifecycle is not ContextLifecycle.CLOSING:
                raise ValueError(
                    "Run close settlement requires its own closing Context"
                )
            active = await self._contexts.read(context_id, _active)
            if active is not None:
                command_id = CommandId(
                    derive_intent_digest(
                        "context.close.cancel_inference",
                        str(context_id),
                        str(state.record.revision),
                        str(active.origin.operation_id),
                    )
                )
                try:
                    await self._commands.submit_held(
                        context_id,
                        Command(
                            command_id=command_id,
                            name=TERMINATE_INFERENCE,
                            data=TerminateInference(
                                context_id=context_id,
                                inference_id=active.origin.operation_id,
                                phase=InferencePhase.CANCELLED,
                                message_id=derive_message_id(command_id, 0),
                                occurred_at=self._clock(),
                                source=RuntimeMessageSource(
                                    kind=MessageSourceKind.RUNTIME,
                                    content_authority=MessageAuthority.RUNTIME,
                                    component_id=RuntimeComponentId(
                                        "context.close.cancel_inference"
                                    ),
                                ),
                            ),
                        ),
                        deadline=self._deadline(),
                    )
                except ContextCommandRefused:
                    if await self._contexts.read(context_id, _active) is not None:
                        raise
            await self._cancel_waiting_calls_held(context_id)
            await self.close_open_descendants_held(
                context_id, closing_revision=state.record.revision
            )
        await self._execution.start(context_id)

    async def _cancel_waiting_calls_held(self, context_id: ContextId) -> None:
        """End the calls that still wait for an approval after their code ended."""

        for operation in await self._contexts.read(context_id, calls_left_by_code):
            command_id = derive_syscall_command_id(
                operation.operation_id, "context-closed"
            )
            await self._commands.submit_held(
                context_id,
                Command(
                    command_id=command_id,
                    name=RECORD_OPERATION,
                    data=RecordOperation(
                        operation_id=operation.operation_id,
                        occurred_at=self._clock(),
                        end_message_id=derive_message_id(command_id, 0),
                        end=OperationEnd(
                            outcome=OperationOutcome.CANCELLED,
                            error=SyscallError(
                                category=SyscallErrorCategory.POLICY,
                                code=SyscallErrorCode("context_closed_before_approval"),
                                developer=DeveloperDiagnostic(
                                    summary="The Context closed before this call was approved"
                                ),
                                agent_sentence=call_outcome_sentence(
                                    str(operation.request.name),
                                    CallOutcome.NOT_STARTED,
                                    "its Context closed before a decision",
                                ),
                                details={"operation_id": str(operation.operation_id)},
                            ),
                        ),
                    ),
                ),
                deadline=self._deadline(),
            )

    async def repair_closed_ancestors(
        self, read_lifecycle: Callable[[ContextId], Awaitable[ContextLifecycle]]
    ) -> None:
        """Close every open Context found under a closed one, once, at Host start.

        Data written before closing cascaded can hold a CLOSED parent with an
        open child; the same cascade request closes it, and a second start
        finds nothing open to close.
        """

        async with self._coordinator.hold():
            directory = self._directory()
            parents = frozenset(
                entry.intent.parent_context_id
                for entry in directory.entries
                if entry.phase is ContextProvisioningPhase.READY
            )
            for entry in directory.entries:
                # Only a Context with a provisioned child can hold an open one.
                if (
                    entry.phase is not ContextProvisioningPhase.READY
                    or entry.intent.context_id not in parents
                ):
                    continue
                try:
                    context_id = entry.intent.context_id
                    if await read_lifecycle(
                        context_id
                    ) is ContextLifecycle.CLOSED and await self._has_open_descendant(
                        directory, context_id, read_lifecycle
                    ):
                        state = await self._contexts.now(context_id)
                        if state.record.lifecycle is not ContextLifecycle.CLOSED:
                            continue
                        await self.close_open_descendants_held(
                            context_id, closing_revision=state.record.revision
                        )
                except ContextRuntimeUnavailableError:
                    # A quarantined owner stays unavailable as before; its
                    # repair waits for the recovery that reopens it.
                    continue

    @staticmethod
    async def _has_open_descendant(
        directory: ContextDirectory,
        context_id: ContextId,
        read_lifecycle: Callable[[ContextId], Awaitable[ContextLifecycle]],
    ) -> bool:
        """Whether the repair has anything to close, read without opening an owner."""

        for descendant_id in directory.descendant_context_ids(context_id):
            entry = directory.entry(descendant_id)
            if (
                entry is not None
                and entry.phase is ContextProvisioningPhase.READY
                and await read_lifecycle(descendant_id) is ContextLifecycle.OPEN
            ):
                return True
        return False

    async def close_open_descendants_held(
        self, context_id: ContextId, *, closing_revision: int
    ) -> None:
        """Request close on every open descendant of a non-open Context."""

        self._coordinator.require_held()
        directory = self._directory()
        for descendant_id in directory.descendant_context_ids(context_id):
            entry = directory.entry(descendant_id)
            if entry is None or entry.phase is not ContextProvisioningPhase.READY:
                continue
            descendant = await self._contexts.now(descendant_id)
            if descendant.record.lifecycle is not ContextLifecycle.OPEN:
                continue
            command_id = cascade_close_command_id(
                context_id, closing_revision, descendant_id
            )
            await self._commands.submit_held(
                descendant_id,
                Command(
                    command_id=command_id,
                    name=REQUEST_CONTEXT_CLOSE,
                    data=RequestContextClose(
                        context_id=descendant_id,
                        expected_revision=descendant.record.revision,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("context.close.cascade"),
                        ),
                    ),
                ),
                deadline=self._deadline(),
            )
