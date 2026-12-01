"""An operator-created Context has no creator operation to notify."""

import pytest
from helpers.long_context_history import long_context
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_goal_completion import ContextGoalCompletion
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId


class _Snapshots:
    def __init__(self, state: ContextState) -> None:
        self.state = state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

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
