"""How the start of a Context ends the calls its last Host left open.

Nothing is sent again. A call that had started may have taken effect, so its
outcome is unknown unless something else proves it. One that had not started
goes on, when it waits for an approval its Context still allows, or ends.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.app.im_setup_restart import (
    SetupAccountExists,
    SetupSession,
    lost_setup_end,
    lost_setup_session,
)
from perdura.kernel.context.app_shell import SHELL_INVOCATION
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import MESSAGE, OPERATION
from perdura.kernel.inbox.claims import calling_code
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.handle_identity import handle_public_identity
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import ContextId, OccurredAt, OperationId


class OperationRecoveryRuntime(ContextReads, Protocol):
    def command_time(self) -> OccurredAt: ...

    def new_deadline(self) -> LocalDeadline: ...

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


type DiscardFile = Callable[[ContextId, OperationId], Awaitable[None]]


async def _no_file(_context: ContextId, _operation: OperationId) -> None:
    return None


async def _no_setup_account(_context: ContextId, _platform: str, _name: str) -> bool:
    return False


@dataclass(frozen=True)
class RecordedOperationRecovery:
    runtime: OperationRecoveryRuntime
    owns_live_operation: Callable[[OperationId], bool] = lambda _: False
    setup_account_exists: SetupAccountExists = _no_setup_account
    # Removes the half written file a lost call left.
    discard_file: DiscardFile = _no_file

    async def catch_up(self, context_id: ContextId) -> None:
        now = self.runtime.command_time()

        def left_open(
            rows: ContextRows,
        ) -> tuple[
            tuple[NativeOperationRecord, OperationEnd, SetupSession | None], ...
        ]:
            return tuple(
                (operation, end, lost_setup_session(rows, operation))
                for operation in rows.where(OPERATION, *OPERATION.unfinished)
                if (end := self._end(rows, operation, now)) is not None
            )

        for operation, end, setup in await self.runtime.read(context_id, left_open):
            # HTTP can admit an App's call before this Context's observers
            # start. Its live owner holds the id until it ends the call.
            if self.owns_live_operation(operation.operation_id):
                continue
            if operation.phase is OperationPhase.EXECUTING and setup is not None:
                # The setup may have reached what it was for.
                end = await lost_setup_end(
                    operation, setup, account_exists=self.setup_account_exists
                )
            await self.discard_file(context_id, operation.operation_id)
            command_id = derive_syscall_command_id(
                operation.operation_id, f"recovered-{end.outcome.value}"
            )
            await self.runtime.submit(
                context_id,
                Command(
                    command_id=command_id,
                    name=RECORD_OPERATION,
                    data=RecordOperation(
                        operation_id=operation.operation_id,
                        occurred_at=now,
                        end=end,
                        end_message_id=derive_message_id(command_id, 0),
                    ),
                ),
                deadline=self.runtime.new_deadline(),
            )

    def _end(
        self, rows: RowReader, operation: NativeOperationRecord, now: OccurredAt
    ) -> OperationEnd | None:
        """How this open call ends, or None while it goes on."""

        identity = operation.operation_id
        if isinstance(operation.origin, MessageOperationOrigin):
            # The loop that sends it also ends an attempt that was cut off.
            return None
        if operation.phase is OperationPhase.EXECUTING:
            if _greeting_was_posted(rows, operation):
                return None
            return OperationEnd(
                outcome=OperationOutcome.OUTCOME_UNKNOWN,
                error=lost_outcome_error(identity),
            )
        if (
            isinstance(operation.origin, AppPortOperationOrigin)
            and operation.request.name == SHELL_INVOCATION
        ):
            return _ended_without_result(
                identity,
                OperationOutcome.CANCELLED,
                SyscallErrorCategory.EXTERNAL,
                "shell_invocation_did_not_run",
                "The shell invocation was interrupted before dispatch",
            )
        if operation.authorization is not None:
            if calling_code(rows, operation) is not None:
                return None
            return _ended_without_result(
                identity,
                OperationOutcome.CANCELLED,
                SyscallErrorCategory.POLICY,
                "authorization_source_not_live",
                "Authorization wait cannot continue because its source is no "
                "longer live",
            )
        if operation.deadline_at is None or now < operation.deadline_at:
            return None
        return _ended_without_result(
            identity,
            OperationOutcome.TIMED_OUT,
            SyscallErrorCategory.TIMEOUT,
            "deadline_expired_before_effect",
            "Operation deadline expired before effect dispatch",
        )


def lost_outcome_error(operation_id: OperationId) -> SyscallError:
    """Why a call that started, and whose result was never recorded, is unknown."""

    return _recovery_error(
        operation_id,
        SyscallErrorCategory.EXTERNAL,
        "terminal_outcome_unavailable",
        "Effect may have run without a durable terminal result",
    )


def _greeting_was_posted(rows: RowReader, operation: NativeOperationRecord) -> bool:
    """Whether the send of a posted greeting ends this activation."""

    identity = handle_public_identity(operation)
    return (
        isinstance(identity, IMActivationIdentity)
        and identity.delivery is not None
        and rows.get(MESSAGE, str(identity.delivery.message_id)) is not None
    )


def _ended_without_result(
    operation_id: OperationId,
    outcome: OperationOutcome,
    category: SyscallErrorCategory,
    code: str,
    summary: str,
) -> OperationEnd:
    return OperationEnd(
        outcome=outcome, error=_recovery_error(operation_id, category, code, summary)
    )


def _recovery_error(
    operation_id: OperationId, category: SyscallErrorCategory, code: str, summary: str
) -> SyscallError:
    return SyscallError(
        category=category,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details={"operation_id": str(operation_id)},
    )


__all__ = [
    "OperationRecoveryRuntime",
    "RecordedOperationRecovery",
    "lost_outcome_error",
]
