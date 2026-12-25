"""Thin v0.1.4 RunOwnedOperationPort compatibility adapters over current runtime authorities.

Built-in drivers do not call this module. Every adapter here delegates directly
to the current runtime's existing Context rows, commands, and configuration
reads — no second store, no second permission decision, and no second way to
run an operation.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.web_search_configuration import PreparedWebSearchService
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.execution.run_communication_operations import (
    _session_of_channel,
)
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallExecutionStarted,
    handle_command_id,
)
from perdura.primitive.identities import ChannelId, OperationId

if TYPE_CHECKING:
    from perdura.infra.runtime.execution.operation_executor import (
        RunOwnedOperationExecutor,
    )


def handle_start_command(
    executor: RunOwnedOperationExecutor, operation_id: OperationId
) -> Command:
    """Build the RECORD_OPERATION command that starts a deferred Handle operation."""

    command_id = handle_command_id(operation_id, "execution-started")
    now = executor.clock()
    return Command(
        command_id=command_id,
        name=RECORD_OPERATION,
        data=RecordOperation(
            operation_id=operation_id,
            occurred_at=now,
            started=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=now,
            ),
        ),
    )


async def record_handle_operation_started(
    executor: RunOwnedOperationExecutor, operation_id: OperationId
) -> None:
    """Commit EXECUTING for a deferred Handle operation submitted with defer_start=True."""

    async with executor.coordinator.hold():
        record = await executor.read(
            lambda rows: rows.get(OPERATION, str(operation_id))
        )
        if record is None or not executor._made(record):
            raise ContextAccessDenied("Handle start does not match its recorded owner")
        if record.phase is not OperationPhase.REQUEST_COMMITTED:
            raise ContextAccessDenied(
                "Handle start requires its operation to be unsent"
            )
        await executor.commands.submit_held(
            executor.context_id,
            handle_start_command(executor, operation_id),
            deadline=executor.deadline_factory(),
        )


async def read_web_search_service(
    executor: RunOwnedOperationExecutor, provider: WebSearchProvider
) -> PreparedWebSearchService:
    """Read the configured keyed web search service through the current search authority."""

    if executor.coordinator.held_by_current_task():
        return await executor._read_web_search_service_held(provider)
    async with executor.coordinator.hold():
        return await executor._read_web_search_service_held(provider)


def im_session_of_channel(
    executor: RunOwnedOperationExecutor, channel_id: str
) -> str | None:
    """Return the IM session endpoint attached to a Context channel, if any."""

    executor.read_at_once(executor._source)
    return executor.read_at_once(
        partial(_session_of_channel, channel_id=ChannelId(channel_id))
    )
