"""Agent controls target the work current at canonical command decision."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_agent_run_control import ContextAgentRunControl
from perdura.kernel.context.control import (
    CONTROL_CONTEXT,
    ControlContext,
    context_control_commands,
    context_control_messages,
)
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, RunId


class _Access:
    def __init__(self, *, authorized: bool = True) -> None:
        self.state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
        self.authorized = authorized
        self.commands = []
        self.state_at_submit = None

    async def validate_call(self, caller, operation, arguments):
        assert caller.context_id == ContextId("parent-context")
        assert operation is ContextHostOperation.CANCEL
        assert arguments["context_id"] == LONG_CONTEXT_ID
        return self.state

    async def target(self, caller, target_context_id, access):
        del caller
        assert target_context_id == LONG_CONTEXT_ID
        assert access in {FileAccess.READ_ONLY, FileAccess.READ_WRITE}
        if not self.authorized:
            raise ContextAccessDenied("Context control is not authorized")
        return self.state

    async def submit_target(self, caller, target_context_id, command):
        del caller
        assert target_context_id == LONG_CONTEXT_ID
        if self.state_at_submit is not None:
            self.state = self.state_at_submit
        (definition,) = context_control_commands()
        (message,) = definition.decision(command.data, self.state)
        self.commands.append(command)
        (projection,) = context_control_messages()
        self.state = projection.reducer(self.state, message)


class _Coordinator:
    @asynccontextmanager
    async def hold(self):
        yield


def _control(*, authorized: bool = True):
    access = _Access(authorized=authorized)
    return (
        ContextAgentRunControl(
            access=access,
            coordinator=_Coordinator(),
            clock=lambda: OccurredAt(10),
        ),
        access,
    )


def _caller() -> ContextCaller:
    """The parent Agent controlling the Context below it."""

    return ContextCaller(
        context_id=ContextId("parent-context"),
        run_id=RunId("run-0"),
        operation_id=OperationId("control-1"),
    )


@pytest.mark.asyncio
async def test_cancel_preserves_the_instructions_and_controls_current_work() -> None:
    control, access = _control()
    before = access.state

    result = await control.control(
        _caller(),
        context_id=LONG_CONTEXT_ID,
        action=ContextControlAction.CANCEL,
    )

    assert result == {
        "context_id": LONG_CONTEXT_ID,
        "paused": False,
    }
    (command,) = access.commands
    assert command.name == CONTROL_CONTEXT
    assert isinstance(command.data, ControlContext)
    assert command.data.action is ContextControlAction.CANCEL
    assert access.state.record.control_revision == before.record.control_revision + 1
    assert access.state.record.instructions == before.record.instructions


@pytest.mark.asyncio
async def test_cancel_refuses_an_unauthorized_context_before_submitting() -> None:
    control, access = _control(authorized=False)
    before = access.state

    with pytest.raises(ContextAccessDenied, match="not authorized"):
        await control.control(
            _caller(),
            context_id=LONG_CONTEXT_ID,
            action=ContextControlAction.CANCEL,
        )

    assert access.commands == []
    assert access.state == before


@pytest.mark.asyncio
async def test_cancel_uses_the_revision_current_at_command_decision() -> None:
    control, access = _control()
    successor = long_context(runs=2, steps_per_run=1, messages_per_run=0).state
    access.state_at_submit = successor.model_copy(
        update={"record": successor.record.model_copy(update={"control_revision": 1})}
    )
    await control.control(
        _caller(), context_id=LONG_CONTEXT_ID, action=ContextControlAction.CANCEL
    )
    assert access.state.record.control_revision == 2
    assert (
        access.state.record.control_execution_id == successor.runs[-1].invocation.run_id
    )
