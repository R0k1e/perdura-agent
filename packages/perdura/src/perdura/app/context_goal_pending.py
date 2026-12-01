"""Prove that an executing creation operation still has its durable child owner."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context_operations import (
    CONTEXT_CREATION_OPERATIONS,
)
from perdura.abi.execution.syscall import OperationRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.identities import ContextId


class GoalPendingSnapshots(Protocol):
    async def current(self, context_id: ContextId) -> ContextState: ...


@dataclass(frozen=True)
class ContextGoalPendingProof:
    contexts: GoalPendingSnapshots
    directory: Callable[[], ContextDirectory]

    async def __call__(self, state: ContextState, operation: OperationRecord) -> bool:
        if (
            operation.context_id != state.record.context_id
            or operation.request.name not in CONTEXT_CREATION_OPERATIONS
        ):
            return False
        entry = next(
            (
                entry
                for entry in self.directory().entries
                if entry.intent.source_operation_identity
                == (operation.context_id, operation.run_id, operation.operation_id)
            ),
            None,
        )
        if entry is None:
            return False
        # The goal's creator is the child's current record, so the proof
        # loads no history of the child.
        child = await self.contexts.current(entry.intent.context_id)
        creator = child.record.goal_signature.creator
        return creator is not None and (
            creator.context_id,
            creator.execution_id,
            creator.operation_id,
        ) == (operation.context_id, operation.run_id, operation.operation_id)
