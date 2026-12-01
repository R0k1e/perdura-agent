"""Freeze authorized reference versions in the same admission as a Step start."""

from collections.abc import Callable, Mapping
from typing import Protocol

from perdura.abi.context_reference import ReferenceRecord, ResolvedReference
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.reference_input import (
    ReferenceInputKind,
    StepReferenceAvailable,
    StepReferenceInput,
    StepReferenceUnavailable,
)
from perdura.abi.notice.message import require_closed_frozen_model_instance
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_export_reads import ContextExportReads
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.run.commands import StartStep
from perdura.kernel.run.messages import STEP_STARTED, StepStarted
from perdura.primitive.identities import CommandId, ContextId, MessageId, RunId, StepId


class StepAdmissionContexts(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def get_messages(
        self, context_id: ContextId, message_ids: tuple[MessageId, ...]
    ) -> Mapping[MessageId, PositionedMessage]: ...


class StepAdmissionCommands(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class StepReferenceMaterializer(Protocol):
    async def __call__(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
        reference: ResolvedReference,
        content: bytes,
    ) -> StepReferenceAvailable: ...


class StepAdmissionReplanRequired(Exception):
    """Current committed input requires another continuation decision."""


class ContextStepAdmission:
    def __init__(
        self,
        *,
        contexts: StepAdmissionContexts,
        commands: StepAdmissionCommands,
        coordinator: ContextAdmissionCoordinator,
        configurations: ContextRuntimeQueries,
        exports: ContextExportReads,
        inputs: StepReferenceMaterializer,
        deadline: Callable[[], LocalDeadline],
    ) -> None:
        self._contexts = contexts
        self._commands = commands
        self._coordinator = coordinator
        self._configurations = configurations
        self._exports = exports
        self._inputs = inputs
        self._deadline = deadline

    async def __call__(
        self,
        command: Command,
        *,
        replan: Callable[[ContextState], StartStep] | None = None,
    ) -> AppendReceipt:
        if not isinstance(command.data, StartStep):
            raise ValueError("Step admission accepts only the actual StartStep command")
        data = command.data
        async with self._coordinator.hold():
            receipt = await self._contexts.read_command_receipt(
                data.context_id, command.command_id
            )
            if receipt is not None:
                messages = await self._contexts.get_messages(
                    data.context_id, receipt.receipt.message_ids
                )
                starts = tuple(
                    item[2]
                    for item in messages.values()
                    if item[2].meta.name == STEP_STARTED
                )
                if len(starts) != 1:
                    raise ValueError(
                        "Step admission receipt must retain exactly one Step start"
                    )
                started = require_closed_frozen_model_instance(
                    starts[0].data,
                    model_type=StepStarted,
                    location="context.step_admission.retry",
                )
                bindings = started.step.reference_inputs
            else:
                await self._configurations.require_context_access_held(data.context_id)
                state = await self._contexts.snapshot(data.context_id)
                state.run(data.run_id)
                if replan is not None:
                    data = replan(state)
                bindings = tuple(
                    [
                        await self._resolve(data, reference)
                        for reference in state.references
                    ]
                )
            if data.reference_inputs and data.reference_inputs != bindings:
                raise ValueError(
                    "Step reference inputs are determined by their actual admission"
                )
            admitted = command.model_copy(
                update={"data": data.model_copy(update={"reference_inputs": bindings})}
            )
            return await self._commands.submit_held(
                data.context_id, admitted, deadline=self._deadline()
            )

    async def _resolve(
        self, step: StartStep, reference: ReferenceRecord
    ) -> StepReferenceInput:
        try:
            resolved = await self._exports.resolve_held(reference)
            content = await self._exports.read_held(reference, resolved.export)
        except ContextAccessDenied:
            return self._unavailable(reference, denied=True)
        except (ContextRuntimeUnavailableError, LookupError, ResourceNotRegistered):
            return self._unavailable(reference, denied=False)
        return await self._inputs(
            context_id=step.context_id,
            run_id=step.run_id,
            step_id=step.step_id,
            reference=resolved,
            content=content,
        )

    @staticmethod
    def _unavailable(
        reference: ReferenceRecord, *, denied: bool
    ) -> StepReferenceUnavailable:
        return StepReferenceUnavailable(
            kind=ReferenceInputKind.ACCESS_DENIED
            if denied
            else ReferenceInputKind.UNAVAILABLE,
            reference_id=reference.reference_id,
            source_context_id=reference.source_context_id,
            export_id=reference.export_id,
            label=reference.label,
        )
