"""Finish released Context scopes through the same admitted command writer."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    FinalizeContextClose,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    RuntimeComponentId,
)


class ContextCloseCommandPort(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ClosedContextSnapshots(Protocol):
    async def current(self, context_id: ContextId) -> ContextState: ...


class ContextCloseCompletion:
    def __init__(
        self,
        *,
        contexts: ClosedContextSnapshots,
        directory: Callable[[], ContextDirectory],
        commands: ContextCloseCommandPort,
        coordinator: ContextAdmissionCoordinator,
        deadline: Callable[[], LocalDeadline],
        clock: Callable[[], OccurredAt],
        begin_settlement: Callable[[ContextId], Awaitable[None]],
        closed: Callable[[ContextId], Awaitable[None]],
    ) -> None:
        self._contexts = contexts
        self._directory = directory
        self._commands = commands
        self._coordinator = coordinator
        self._deadline = deadline
        self._clock = clock
        self._begin_settlement = begin_settlement
        self._closed = closed

    async def begin_settlement(self, context_id: ContextId) -> None:
        await self._begin_settlement(context_id)

    async def descendants_closed(self, context_id: ContextId) -> bool:
        async with self._coordinator.hold():
            return await self._descendants_closed_held(context_id)

    async def _descendants_closed_held(self, context_id: ContextId) -> bool:
        directory = self._directory()
        for descendant_id in directory.descendant_context_ids(context_id):
            entry = directory.entry(descendant_id)
            if entry is None or entry.phase is not ContextProvisioningPhase.READY:
                continue
            descendant = await self._contexts.current(descendant_id)
            if descendant.record.lifecycle is not ContextLifecycle.CLOSED:
                return False
        return True

    async def finalize(self, context_id: ContextId, expected_revision: int) -> None:
        """Commit CLOSED, unless a descendant is not CLOSED yet.

        A later log advance wakes the settlement again; nothing waits here.
        """

        async with self._coordinator.hold():
            if not await self._descendants_closed_held(context_id):
                return
            command_id = CommandId(
                derive_intent_digest(
                    "context.close.completion", str(context_id), str(expected_revision)
                )
            )
            await self._commands.submit_held(
                context_id,
                Command(
                    command_id=command_id,
                    name=FINALIZE_CONTEXT_CLOSE,
                    data=FinalizeContextClose(
                        context_id=context_id,
                        expected_revision=expected_revision,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("context.close.completion"),
                        ),
                    ),
                ),
                deadline=self._deadline(),
            )
        # Its observers are stopped, so nothing else wakes what waits for it.
        await self._closed(context_id)
