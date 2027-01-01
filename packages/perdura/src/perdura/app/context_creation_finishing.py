"""Finish at Host start every creation an earlier Host recorded and left.

A creation is recorded in the Instance, then the Context's store is made and
opened, then the Instance acknowledges it. A Host that stops in between leaves
a Context nobody can use, close or delete. Every step has an identity derived
from the recorded creation, so a start that is itself cut off is repeated by the
next one with the same Commands.

A creation that cannot be finished ends when the Context above it is told why; no
later start tries it. What was made stays until a person deletes the Workspace,
which it does not hold up. One that failed for want of a machine resource is
tried by the next start.
"""

from collections.abc import Callable
from typing import Protocol

from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_close_completion import ContextCloseCommandPort
from perdura.app.context_provisioning import ContextProvisioningPort
from perdura.app.context_runtime_queries import ContextQuestions
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.creation import (
    REPORT_AGENT_NOT_CREATED,
    AgentNotCreated,
    ReportAgentNotCreated,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    RuntimeComponentId,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-provisioning"),
)


class FinishingContexts(ContextQuestions, Protocol):
    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...


class RecordedCreationFinishing:
    """`port` asks no parent again: the creation was allowed when recorded."""

    def __init__(
        self,
        *,
        port: ContextProvisioningPort,
        contexts: FinishingContexts,
        commands: ContextCloseCommandPort,
        coordinator: ContextAdmissionCoordinator,
        is_tried_again: Callable[[BaseException], bool],
        deadline: Callable[[], LocalDeadline],
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._port = port
        self._contexts = contexts
        self._commands = commands
        self._coordinator = coordinator
        self._is_tried_again = is_tried_again
        self._deadline = deadline
        self._clock = clock

    async def finish_all(self) -> None:
        for entry in (await self._port.directory()).entries:
            if entry.phase is not ContextProvisioningPhase.INTENT:
                continue
            async with self._coordinator.hold():
                if await self._has_ended(entry):
                    continue
                reason = await self._finish(entry)
                if reason is not None:
                    await self._tell_parent(entry, reason)

    async def _finish(self, entry: ContextDirectoryEntry) -> str | None:
        """Finish one creation, or return why no start can."""

        try:
            opened = await self._port.ensure_context(entry)
        except Exception as error:
            reason = self._lasting_reason(error)
            logger.opt(exception=error).warning(
                "[context-creation] A recorded creation was not finished; "
                "context_id={} ends={}",
                entry.intent.context_id,
                reason is not None,
            )
            return reason
        await self._port.acknowledge(entry, opened)
        return None

    def _lasting_reason(self, error: Exception) -> str | None:
        if self._is_tried_again(error):
            return None
        if isinstance(error, ContextRuntimeUnavailableError):
            return error.lasting_reason
        if isinstance(error, OSError):
            return f"its folders could not be made ({error.strerror or 'no reason'})"
        return None

    async def _has_ended(self, entry: ContextDirectoryEntry) -> bool:
        """Whether its parent was told that it could not be created."""

        parent_id = entry.intent.parent_context_id
        if parent_id is None:
            return False
        try:
            told = await self._contexts.read_command_receipt(
                parent_id, _report_command_id(entry)
            )
        except ContextRuntimeUnavailableError:
            return False
        return told is not None

    async def _tell_parent(self, entry: ContextDirectoryEntry, reason: str) -> None:
        """Tell the Context above. One that is closed or cannot serve is told later."""

        intent = entry.intent
        parent_id = intent.parent_context_id
        if parent_id is None:
            return
        command_id = _report_command_id(entry)
        try:
            await self._commands.submit_held(
                parent_id,
                Command(
                    command_id=command_id,
                    name=REPORT_AGENT_NOT_CREATED,
                    data=ReportAgentNotCreated(
                        agent=AgentNotCreated(
                            context_id=intent.context_id,
                            operation_id=intent.operation_id,
                            instructions=intent.instructions,
                            reason=reason,
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=_SOURCE,
                    ),
                ),
                deadline=self._deadline(),
            )
        except (ContextCommandRefused, ContextRuntimeUnavailableError) as error:
            logger.debug("Context {} was not told: {}", parent_id, error)


def _report_command_id(entry: ContextDirectoryEntry) -> CommandId:
    return CommandId(
        derive_intent_digest(
            "context.report_agent_not_created", str(entry.intent.context_id)
        )
    )


__all__ = ["RecordedCreationFinishing"]
