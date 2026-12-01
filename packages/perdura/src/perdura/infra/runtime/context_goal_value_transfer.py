"""Copy the canonical goal value to its creator under one stable operation slot."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from anyio import to_thread
from perdura.abi.execution.python_value import PythonValueRef
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.context.goal import ContextGoalOutcome, ContextGoalReturned
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.primitive.identities import OccurredAt


@dataclass(frozen=True)
class FilesystemGoalResultTransfer:
    instance_root: Path
    clock: Callable[[], OccurredAt]

    async def to_source(self, state: ContextState) -> ContextGoalOutcome:
        outcome = state.record.goal_outcome
        creator = state.record.goal_signature.creator
        if outcome is None or creator is None:
            raise ValueError(
                "Goal value transfer requires its committed outcome and creator"
            )
        if not isinstance(outcome, ContextGoalReturned) or not isinstance(
            outcome.value, PythonValueRef
        ):
            return outcome
        target = FilesystemPythonValueRepository(
            context_store_root(self.instance_root, state.record.context_id)
        )
        source = FilesystemPythonValueRepository(
            context_store_root(self.instance_root, creator.context_id)
        )
        copied = await to_thread.run_sync(
            partial(
                source.copy_from,
                target,
                outcome.value,
                producer=PythonValueProducer(
                    kind=PythonValueProducerKind.OPERATION,
                    producer_id=PythonValueProducerId(str(creator.operation_id)),
                ),
                slot=PythonValueSlot.CONTEXT_RETURN_VALUE,
                created_at=outcome.occurred_at,
            )
        )
        return outcome.model_copy(update={"value": copied})
