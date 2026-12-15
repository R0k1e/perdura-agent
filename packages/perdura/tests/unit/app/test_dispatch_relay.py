"""An operator-created Context has no creator operation to notify."""

import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.syscall import OperationRecord
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_goal_completion import ContextGoalCompletion
from perdura.kernel.context.goal import ContextGoalCreator, ContextGoalReturned
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import CommandId, ContextId, OperationId


class _Snapshots:
    def __init__(self, state: ContextState) -> None:
        self.state = state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def read_goal_creator_operation(
        self, context_id: ContextId, operation_id: OperationId
    ) -> OperationRecord:
        raise AssertionError("This Context has no creator Operation to read")

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state


class _NoSubmission:
    async def submit_held(self, context_id, command, *, deadline):
        raise AssertionError("An operator-created Context has no creator to notify")


class _NoTransfer:
    async def to_source(self, state):
        raise AssertionError("An operator-created Context has no source owner")


@pytest.mark.anyio
async def test_operator_context_completion_does_not_create_a_dispatch_relay() -> None:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    completion = ContextGoalCompletion(
        contexts=_Snapshots(state),
        commands=_NoSubmission(),
        coordinator=ContextAdmissionCoordinator(),
        deadline=lambda: None,
        return_values=_NoTransfer(),
    )
    await completion(state.runs[0])


@pytest.mark.anyio
async def test_already_delivered_goal_does_not_read_creator_history() -> None:
    state = long_context(runs=2, steps_per_run=1, messages_per_run=0).state
    run = state.runs[0]
    step = state.steps[0]
    assert step.terminal_message_id is not None and step.terminal_at is not None
    outcome = ContextGoalReturned(
        message_id=step.terminal_message_id,
        occurred_at=step.terminal_at,
        execution_id=run.invocation.run_id,
        step_id=step.step_id,
    )
    original = next(
        item for item in state.operations.operations if item.outcome is not None
    )
    assert original.run_id is not None
    creator = ContextGoalCreator(
        context_id=ContextId("creator"),
        execution_id=original.run_id,
        operation_id=original.operation_id,
    )
    completion_id = CommandId(
        derive_intent_digest(
            "context.goal.completion",
            str(creator.operation_id),
            str(outcome.message_id),
        )
    )
    operation = original.model_copy(
        update={
            "context_id": creator.context_id,
            "terminal_message_id": derive_message_id(completion_id, 0),
        }
    )
    child = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "goal_signature": state.record.goal_signature.model_copy(
                        update={"creator": creator}
                    ),
                    "goal_outcome": outcome,
                }
            )
        }
    )

    class CurrentAndCreator(_Snapshots):
        async def current(self, context_id: ContextId) -> ContextState:
            assert context_id == child.record.context_id
            return child

        async def snapshot(self, context_id: ContextId) -> ContextState:
            raise AssertionError("Already delivered completion needs no history")

        async def read_goal_creator_operation(
            self, context_id: ContextId, operation_id: OperationId
        ) -> OperationRecord:
            assert (context_id, operation_id) == (
                creator.context_id,
                creator.operation_id,
            )
            return operation

    complete = ContextGoalCompletion(
        contexts=CurrentAndCreator(child),
        commands=_NoSubmission(),
        coordinator=ContextAdmissionCoordinator(),
        deadline=lambda: None,
        return_values=_NoTransfer(),
    )
    await complete(run)
