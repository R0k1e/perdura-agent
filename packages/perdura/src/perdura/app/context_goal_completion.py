"""Recover the idempotent handoff from a child goal commit to creator readiness.

A workspace Personal opened also tells Personal each result it delivered,
once the execution that delivered it parks or ends, whether or not its goal
settled.
"""

from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.context.goal import ContextGoalCreator, ContextGoalOutcome
from perdura.kernel.context.result_delivered import (
    RECORD_CONTEXT_RESULT_DELIVERED,
    ContextResultDelivered,
    DeliveredResultFile,
    RecordContextResultDelivered,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import PublishedResult, delivery_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.context_goal_completion import (
    plan_context_goal_completion,
    plan_context_goal_restatement,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import CommandId, ContextId, OperationId


class GoalCompletionSnapshots(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    async def current(self, context_id: ContextId) -> ContextState: ...

    async def read_goal_creator_operation(
        self, context_id: ContextId, operation_id: OperationId
    ) -> OperationRecord: ...


class GoalCompletionCommands(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class GoalResultTransfer(Protocol):
    async def to_source(self, state: ContextState) -> ContextGoalOutcome: ...


class ContextGoalCompletion:
    def __init__(
        self,
        *,
        contexts: GoalCompletionSnapshots,
        commands: GoalCompletionCommands,
        coordinator: ContextAdmissionCoordinator,
        deadline: Callable[[], LocalDeadline],
        return_values: GoalResultTransfer,
    ) -> None:
        self._contexts = contexts
        self._commands = commands
        self._coordinator = coordinator
        self._deadline = deadline
        self._return_values = return_values
        # Deliveries already told in this process; the command identity keeps
        # a retold one idempotent after a restart.
        self._told: set[CommandId] = set()

    async def __call__(self, run: RunRecord) -> None:
        async with self._coordinator.hold():
            target = await self._contexts.current(run.invocation.context_id)
            creator = target.record.goal_signature.creator
            if creator is None:
                return
            if target.record.layer is AgentRole.WORKSPACE:
                await self._tell_deliveries(target, creator, run)
            if target.record.goal_outcome is None:
                return
            operation = await self._contexts.read_goal_creator_operation(
                creator.context_id, creator.operation_id
            )
            if operation.outcome is not None:
                # Settled at an earlier outcome: a reopened child that settled
                # again restates its readiness with the newer outcome. The
                # child's goal is its current record, so a child whose outcome
                # its creator already holds loads none of its history.
                restatement = plan_context_goal_restatement(
                    target.record.context_id,
                    target.record.goal_signature,
                    target.record.goal_outcome,
                    operation,
                )
                if restatement is not None:
                    await self._commands.submit_held(
                        creator.context_id, restatement, deadline=self._deadline()
                    )
                return
            # Handing the outcome to its creator reads the completed state.
            target = await self._contexts.snapshot(run.invocation.context_id)
            if target.record.goal_outcome is None:
                return
            outcome = await self._return_values.to_source(target)
            command = plan_context_goal_completion(
                target.record.context_id,
                target.record.goal_signature,
                outcome,
                operation,
            )
            await self._commands.submit_held(
                creator.context_id, command, deadline=self._deadline()
            )

    async def _tell_deliveries(
        self, target: ContextState, creator: ContextGoalCreator, run: RunRecord
    ) -> None:
        """Tell Personal each result this execution of its workspace delivered.

        One WorkItem completion publishes its new file versions together, so
        they are told as one result.
        """

        completions: dict[tuple[object, ...], list[PublishedResult]] = {}
        for version in target.results.versions:
            if version.run_id == run.invocation.run_id:
                key = (version.work_item_id, version.occurred_at, version.title)
                completions.setdefault(key, []).append(version)
        for versions in completions.values():
            command_id = CommandId(
                derive_intent_digest(
                    "context.result.delivered",
                    str(creator.operation_id),
                    *(str(version.ref.version_id) for version in versions),
                )
            )
            if command_id in self._told:
                continue
            command = Command(
                command_id=command_id,
                name=RECORD_CONTEXT_RESULT_DELIVERED,
                data=RecordContextResultDelivered(
                    context_id=creator.context_id,
                    delivered=ContextResultDelivered(
                        context_id=target.record.context_id,
                        operation_id=creator.operation_id,
                        owner_run_id=creator.execution_id,
                        title=versions[0].title,
                        files=tuple(
                            DeliveredResultFile(
                                id=delivery_id(version.ref.version_id),
                                name=version.ref.name,
                            )
                            for version in versions
                        ),
                    ),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=versions[0].occurred_at,
                ),
            )
            await self._commands.submit_held(
                creator.context_id, command, deadline=self._deadline()
            )
            self._told.add(command_id)
