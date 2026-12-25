"""A syscall command is written once, and an execution owns its calls.

Every observation is taken through the production Context Command write path: the
real Command registry decides and one real SQLite Context log commits the batch. A refusal is observed as the error the caller receives
together with an available owner and a log that did not grow -- which is what "refused before append"
means for a caller.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.active_code_run import active_code_run, admit_active_code
from helpers.actor_deadline import actor_test_deadline
from helpers.native_external_runs import NativeExternalRuns
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OperationId,
)
from perdura.primitive.operation_identity import (
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)

pytestmark = pytest.mark.contract_family("runtime.storage")


@dataclass(frozen=True)
class ContextWritePath:
    opened: NativeExternalRuns
    context_id: ContextId
    origin: CodeRunOperationOrigin
    bystander_context_id: ContextId

    async def read(self, question):
        return await self.opened.contexts.read(self.context_id, question)

    async def position(self) -> LogPosition:
        return (await self.opened.contexts.now(self.context_id)).position

    async def operation(self, operation_id: OperationId):
        return await self.read(lambda rows: rows.get(OPERATION, str(operation_id)))

    async def of_code_run(self, claim_id: MessageId):
        return await self.read(
            lambda rows: rows.where(OPERATION, "claim", str(claim_id))
        )

    async def operations(self):
        return await self.read(lambda rows: rows.all(OPERATION))

    async def commit(self, command: Command) -> None:
        await self.opened.commands.submit(
            self.context_id, command, deadline=actor_test_deadline()
        )

    async def read_by_name(self, name):
        return await self.opened.contexts.read_by_name(
            self.context_id, name, after=LogPosition(0), limit=1000
        )


def _command(data: RecordOperation, *, command_id: str) -> Command:
    return Command(command_id=CommandId(command_id), name=RECORD_OPERATION, data=data)


def _sandbox_operation_id(owner_id: MessageId, ordinal: int) -> OperationId:
    return OperationId(
        derive_operation_id(
            step_id=str(owner_id),
            operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL + ordinal,
        )
    )


def _request_command(
    job: ContextWritePath,
    *,
    operation_id: OperationId,
    command_id: str,
    occurred_at: float = 100.0,
) -> Command:
    return _command(
        RecordOperation(
            operation_id=operation_id,
            occurred_at=occurred_at,
            request=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=operation_id,
                context_id=job.context_id,
                run_id=None,
                origin=job.origin,
                request=SyscallRequest(
                    name=SyscallName("shell.execute"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={"count": 16},
                ),
                message_id=derive_message_id(CommandId(command_id), 0),
                occurred_at=occurred_at,
                deadline_at=None,
            ),
        ),
        command_id=command_id,
    )


def _started_command(operation_id: OperationId, *, command_id: str) -> Command:
    return _command(
        RecordOperation(
            operation_id=operation_id,
            occurred_at=100.1,
            started=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=derive_message_id(CommandId(command_id), 0),
                occurred_at=100.1,
            ),
        ),
        command_id=command_id,
    )


def _success_command(operation_id: OperationId, *, command_id: str) -> Command:
    return _command(
        RecordOperation(
            operation_id=operation_id,
            occurred_at=100.2,
            end=OperationEnd(
                outcome=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value={"bytes": "00" * 16}),
            ),
            end_message_id=derive_message_id(CommandId(command_id), 0),
        ),
        command_id=command_id,
    )


@asynccontextmanager
async def _open(store_root: Path, label: str) -> AsyncIterator[ContextWritePath]:
    async with active_code_run(store_root / label) as (opened, context_id, claim):
        bystander_context_id, _ = await admit_active_code(
            opened, key=f"{label}-bystander"
        )
        yield ContextWritePath(
            opened,
            context_id,
            CodeRunOperationOrigin(claim_message_id=claim.claim_id),
            bystander_context_id,
        )


async def _refuses_and_appends_nothing(
    job: ContextWritePath,
    command: Command,
    *,
    error_type: type[Exception],
    match: str,
) -> None:
    """Submit one illegal command and retain a readable, unchanged owner."""

    before_position = await job.position()
    before_requests = len(await job.read_by_name(SYSCALL_REQUESTED))
    before_successes = len(await job.read_by_name(SYSCALL_SUCCEEDED))
    with pytest.raises(error_type, match=match):
        await job.commit(command)
    assert await job.position() == before_position
    assert len(await job.read_by_name(SYSCALL_REQUESTED)) == before_requests
    assert len(await job.read_by_name(SYSCALL_SUCCEEDED)) == before_successes
    available = await job.opened.contexts.now(job.context_id)
    assert available.position == before_position
    bystander = await job.opened.contexts.now(job.bystander_context_id)
    assert bystander.record.context_id == job.bystander_context_id


@pytest.mark.anyio
async def test_one_syscall_commits_its_three_writes_exactly_as_before(
    tmp_path: Path,
) -> None:
    """COST-INDEX-004: the three writes commit the same Messages and row."""

    async with _open(tmp_path, "four-commands") as job:
        claim_id = job.origin.claim_message_id
        operation_id = _sandbox_operation_id(claim_id, 0)
        opening_position = await job.position()

        await job.commit(
            _request_command(
                job,
                operation_id=operation_id,
                command_id="syscall-request",
            )
        )
        await job.commit(_started_command(operation_id, command_id="syscall-started"))
        await job.commit(_success_command(operation_id, command_id="syscall-success"))

        assert await job.position() == LogPosition(opening_position + 3)
        record = await job.operation(operation_id)
        assert record.phase is OperationPhase.SETTLED
        assert record.outcome is OperationOutcome.SUCCEEDED
        assert record.result == SyscallResult(value={"bytes": "00" * 16})
        facts = await job.opened.contexts.read_after(
            job.context_id, opening_position, limit=100
        )
        assert tuple(fact[2].meta.name for fact in facts) == (
            SYSCALL_REQUESTED,
            SYSCALL_EXECUTION_STARTED,
            SYSCALL_SUCCEEDED,
        )
        assert await job.of_code_run(claim_id) == (record,)
        assert await job.operations() == (record,)


@pytest.mark.anyio
async def test_an_illegal_transition_is_refused_before_anything_is_appended(
    tmp_path: Path,
) -> None:
    """COST-INDEX-004: each illegal command is refused with the log unchanged."""

    async with _open(tmp_path, "illegal") as job:
        claim_id = job.origin.claim_message_id
        operation_id = _sandbox_operation_id(claim_id, 0)
        await job.commit(
            _request_command(
                job,
                operation_id=operation_id,
                command_id="syscall-request",
            )
        )

        await _refuses_and_appends_nothing(
            job,
            _request_command(
                job,
                operation_id=operation_id,
                command_id="syscall-request-again",
                occurred_at=101.0,
            ),
            error_type=ContextCommandRefused,
            match="duplicate request",
        )
        await _refuses_and_appends_nothing(
            job,
            _success_command(
                OperationId("operation-never-requested"),
                command_id="syscall-success-unknown",
            ),
            error_type=ContextCommandRefused,
            match="no requested operation",
        )

        await job.commit(_started_command(operation_id, command_id="syscall-started"))
        await job.commit(_success_command(operation_id, command_id="syscall-success"))
        await _refuses_and_appends_nothing(
            job,
            _success_command(operation_id, command_id="syscall-success-again"),
            error_type=ContextCommandRefused,
            match="conflicting settlement",
        )
        record = await job.operation(operation_id)
        assert record.phase is OperationPhase.SETTLED


@pytest.mark.anyio
async def test_every_query_lists_operations_in_the_order_they_were_requested(
    tmp_path: Path,
) -> None:
    """COST-INDEX-005: recorded order is request order, not identity order."""

    async with _open(tmp_path, "recorded-order") as job:
        claim_id = job.origin.claim_message_id
        requested = tuple(
            _sandbox_operation_id(claim_id, ordinal) for ordinal in range(5)
        )
        assert requested != tuple(sorted(requested, key=str))
        for ordinal, operation_id in enumerate(requested):
            await job.commit(
                _request_command(
                    job,
                    operation_id=operation_id,
                    command_id=f"syscall-request-{ordinal}",
                    occurred_at=100.0 + ordinal,
                )
            )

        assert (
            tuple(record.operation_id for record in await job.of_code_run(claim_id))
            == requested
        )
        assert (
            tuple(record.operation_id for record in await job.operations()) == requested
        )
