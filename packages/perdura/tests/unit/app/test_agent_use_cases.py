"""Agent controls target the work current at canonical command decision."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT as TARGET
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_agent_run_control import ContextAgentRunControl
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.rows import context_record
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, RunId


class _Access:
    def __init__(self, context: LivedContext, *, authorized: bool = True) -> None:
        self.context = context
        self.authorized = authorized
        self.commands = []
        self.happens_first = None

    async def validate_call(self, caller, operation, arguments):
        assert caller.context_id == ContextId("parent-context")
        assert operation is ContextHostOperation.CANCEL
        assert arguments["context_id"] == TARGET
        return await self.context.now()

    async def target(self, caller, target_context_id, access):
        del caller
        assert target_context_id == TARGET
        assert access in {FileAccess.READ_ONLY, FileAccess.READ_WRITE}
        if not self.authorized:
            raise ContextAccessDenied("Context control is not authorized")
        return await self.context.now()

    async def submit_target(self, caller, target_context_id, command):
        del caller
        assert target_context_id == TARGET
        if self.happens_first is not None:
            await self.happens_first()
        self.commands.append(command)
        await self.context.happens(command.name, command.data)


class _Coordinator:
    @asynccontextmanager
    async def hold(self):
        yield


async def _control(tmp_path: Path, *, authorized: bool = True):
    """A parent's control of a Context that is answering a person."""

    context = await open_lived_context(tmp_path / "context.db")
    await context.answers(await context.hears("Work"))
    access = _Access(context, authorized=authorized)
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
async def test_cancel_preserves_the_instructions_and_controls_current_work(
    tmp_path: Path,
) -> None:
    control, access = await _control(tmp_path)
    before = await access.context.read(context_record)

    result = await control.control(
        _caller(),
        context_id=TARGET,
        action=ContextControlAction.CANCEL,
    )

    assert result == {
        "context_id": TARGET,
        "paused": False,
    }
    (command,) = access.commands
    assert command.name == CONTROL_CONTEXT
    assert isinstance(command.data, ControlContext)
    assert command.data.action is ContextControlAction.CANCEL
    after = await access.context.read(context_record)
    assert after.control_revision == before.control_revision + 1
    assert after.instructions == before.instructions


@pytest.mark.asyncio
async def test_cancel_refuses_an_unauthorized_context_before_submitting(
    tmp_path: Path,
) -> None:
    control, access = await _control(tmp_path, authorized=False)
    before = await access.context.read(context_record)

    with pytest.raises(ContextAccessDenied, match="not authorized"):
        await control.control(
            _caller(),
            context_id=TARGET,
            action=ContextControlAction.CANCEL,
        )

    assert access.commands == []
    assert await access.context.read(context_record) == before


@pytest.mark.asyncio
async def test_cancel_uses_the_revision_current_at_command_decision(
    tmp_path: Path,
) -> None:
    control, access = await _control(tmp_path)
    successor = []

    async def work_moves_on() -> None:
        await access.context.stops()
        heard = await access.context.hears("More")
        successor.append(await access.context.answers(heard))

    access.happens_first = work_moves_on
    await control.control(
        _caller(), context_id=TARGET, action=ContextControlAction.CANCEL
    )
    after = await access.context.read(context_record)
    assert after.control_revision == 2
    assert after.control_inference_id == successor[0].origin.operation_id
