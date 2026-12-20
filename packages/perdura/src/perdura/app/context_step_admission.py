"""Freeze authorized reference versions in the same admission as a Step start."""

from collections.abc import Callable, Mapping
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import require_closed_frozen_model_instance
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_reference_delivery import ContextReferenceDelivery
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.kernel.run.commands import StartStep
from perdura.kernel.run.messages import STEP_STARTED, StepStarted
from perdura.primitive.identities import CommandId, ContextId, MessageId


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
        references: ContextReferenceDelivery,
        deadline: Callable[[], LocalDeadline],
    ) -> None:
        self._contexts = contexts
        self._commands = commands
        self._coordinator = coordinator
        self._configurations = configurations
        self._references = references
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
                step_id = str(data.step_id)
                bindings = await self._references.deliver_held(
                    state, delivery=lambda _: step_id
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
