"""A Context that closes ends the turn and the calls that still wait in it."""

from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.lived_context import CONTEXT_COMMANDS, LivedContext, open_lived_context
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_run_closing import ContextRunClosing
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE, OPERATION
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


def _directory(context_id: ContextId) -> ContextDirectory:
    """A directory that holds this Context and no child of it."""

    return ContextDirectory(
        personal_context_id=context_id,
        entries=(
            ContextDirectoryEntry(
                intent=ContextProvisioningIntent(
                    context_id=context_id,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    operation_id=OperationId("created"),
                    instructions="",
                    initial_responsible=responsible_descriptor(context_id),
                    initial_declarations=ContextDeclarations(),
                    parent_endpoint=None,
                ),
                provisioning_message_id=MessageId("provisioned"),
                phase=ContextProvisioningPhase.READY,
                opened_message_id=MessageId("opened"),
            ),
        ),
    )


class _Owner:
    """The one Context as its supervisor and its command port see it."""

    def __init__(self, context: LivedContext) -> None:
        self._context = context
        self.started: list[ContextId] = []

    async def now(self, context_id: ContextId) -> ContextNow:
        assert context_id == self._context.store.context_id
        return await self._context.store.read(context_now)

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        raise AssertionError(f"Closing decides nothing at once: {context_id}")

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        assert context_id == self._context.store.context_id
        return await self._context.store.read(question)

    def read_at_once[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        raise AssertionError(f"Closing decides nothing at once: {context_id}")

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        committed = await self._context.store.run(
            dict(CONTEXT_COMMANDS),
            command.name,
            command.data,
            command_id=str(command.command_id),
        )
        return committed.receipt

    async def start(self, context_id: ContextId) -> None:
        self.started.append(context_id)


async def test_closing_cancels_the_turn_and_the_call_that_waits_for_a_person(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    claim = await context.runs("code")
    call = await context.calls(
        claim, "email.send", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    await context.asks(call, MessageId("card"))
    await context.ends(claim)
    turn = await context.answers(await context.hears("Do it"))
    await context.asked_to_close()
    owner = _Owner(context)
    closing = ContextRunClosing(
        contexts=owner,
        directory=partial(_directory, context.store.context_id),
        commands=owner,
        coordinator=ContextAdmissionCoordinator(),
        execution=owner,
        deadline=lambda: create_local_deadline(5),
        clock=lambda: OccurredAt(100),
    )

    # Every advance of the log asks again; what has ended stays as it ended.
    for _ in range(2):
        await closing(context.store.context_id)

        ended = await context.store.read(
            lambda rows: rows.get(INFERENCE, str(turn.origin.operation_id))
        )
        assert ended is not None and ended.lifecycle is not None
        assert ended.lifecycle.phase is InferencePhase.CANCELLED
        left = await context.store.read(
            lambda rows: rows.get(OPERATION, str(call.operation_id))
        )
        assert left is not None
        assert left.outcome is OperationOutcome.CANCELLED
    assert len(owner.started) == 2
    await context.close()
