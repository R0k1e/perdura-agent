"""A syscall command reduces once, and an execution owns its calls.

Every observation is taken through the production Context Command write path: the
real Command registry decides, the real reducers fold, and one real SQLite Context
log commits the batch. A refusal is observed as the error the caller receives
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
from helpers.native_active_run import admit_active_run, native_active_run
from helpers.native_external_runs import NativeExternalRuns
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)

pytestmark = pytest.mark.contract_family("runtime.storage")


@dataclass(frozen=True)
class ContextWritePath:
    opened: NativeExternalRuns
    context_id: ContextId
    run_id: RunId | None
    origin: StepOperationOrigin | CodeRunOperationOrigin
    bystander_context_id: ContextId

    @property
    def state(self) -> ContextState:
        return self.opened.contexts.resident_state(self.context_id)

    async def commit(self, command: Command) -> None:
        await self.opened.commands.submit(
            self.context_id, command, deadline=actor_test_deadline()
        )

    async def read_by_name(self, name):
        return await self.opened.contexts.read_by_name(
            self.context_id, name, after=LogPosition(0), limit=1000
        )


def _active_step_id(owner: ContextWritePath) -> StepId:
    assert isinstance(owner.origin, StepOperationOrigin)
    step = owner.state.step(owner.origin.step_id)
    assert step.run_id == owner.run_id
    return step.step_id


def _command(name: CommandName, data, *, command_id: str) -> Command:
    return Command(command_id=CommandId(command_id), name=name, data=data)


def _sandbox_operation_id(owner_id: StepId | MessageId, ordinal: int) -> OperationId:
    return OperationId(
        derive_operation_id(
            step_id=str(owner_id),
            operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL + ordinal,
        )
    )


def _decision_operation_id(step_id: StepId) -> OperationId:
    return OperationId(
        derive_operation_id(
            step_id=str(step_id),
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )


def _request_command(
    job: ContextWritePath,
    *,
    operation_id: OperationId,
    command_id: str,
    name: str = "shell.execute",
    occurred_at: float = 100.0,
) -> Command:
    arguments: dict[str, object] = {"count": 16}
    if name == "model.infer":
        arguments = {
            "driver": LlmDriverSpec(
                kind=DriverKind.LLM,
                model_id="provider/model",
                description="Do the work",
            ).model_dump(mode="json"),
        }
    return _command(
        RECORD_SYSCALL_REQUEST,
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=operation_id,
            context_id=job.context_id,
            run_id=job.run_id,
            origin=job.origin,
            request=SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            message_id=derive_message_id(CommandId(command_id), 0),
            occurred_at=occurred_at,
            deadline_at=None,
        ),
        command_id=command_id,
    )


def _started_command(operation_id: OperationId, *, command_id: str) -> Command:
    return _command(
        RECORD_SYSCALL_EXECUTION_STARTED,
        RecordSyscallExecutionStarted(
            operation_id=operation_id,
            message_id=derive_message_id(CommandId(command_id), 0),
            occurred_at=100.1,
        ),
        command_id=command_id,
    )


def _success_command(operation_id: OperationId, *, command_id: str) -> Command:
    return _command(
        RECORD_SYSCALL_SUCCESS,
        RecordSyscallSuccess(
            operation_id=operation_id,
            result=SyscallResult(value={"bytes": "00" * 16}),
            message_id=derive_message_id(CommandId(command_id), 0),
            occurred_at=100.2,
        ),
        command_id=command_id,
    )


@asynccontextmanager
async def _open_legacy(store_root: Path, label: str) -> AsyncIterator[ContextWritePath]:
    """Use actual HTTP admission and the Context Actor/SQLite command path."""
    async with native_active_run(store_root / label) as (
        opened,
        context_id,
        run_id,
        step_id,
    ):
        bystander_context_id, _, _ = await admit_active_run(
            opened, key=f"{label}-bystander"
        )
        yield ContextWritePath(
            opened,
            context_id,
            run_id,
            StepOperationOrigin(step_id=step_id),
            bystander_context_id,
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
            None,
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

    before_position = job.state.log_position
    before_requests = len(await job.read_by_name(SYSCALL_REQUESTED))
    before_successes = len(await job.read_by_name(SYSCALL_SUCCEEDED))
    with pytest.raises(error_type, match=match):
        await job.commit(command)
    assert job.state.log_position == before_position
    assert len(await job.read_by_name(SYSCALL_REQUESTED)) == before_requests
    assert len(await job.read_by_name(SYSCALL_SUCCEEDED)) == before_successes
    available = await job.opened.contexts.snapshot(job.context_id)
    assert available.log_position == before_position
    bystander = await job.opened.contexts.snapshot(job.bystander_context_id)
    assert bystander.record.context_id == job.bystander_context_id


@pytest.mark.anyio
async def test_one_syscall_commits_its_four_commands_exactly_as_before(
    tmp_path: Path,
) -> None:
    """COST-INDEX-004: the four commands commit the same Messages and state."""

    async with _open(tmp_path, "four-commands") as job:
        assert isinstance(job.origin, CodeRunOperationOrigin)
        claim_id = job.origin.claim_message_id
        operation_id = _sandbox_operation_id(claim_id, 0)
        opening_position = job.state.log_position

        await job.commit(
            _request_command(
                job,
                operation_id=operation_id,
                command_id="syscall-request",
            )
        )
        await job.commit(_started_command(operation_id, command_id="syscall-started"))
        await job.commit(_success_command(operation_id, command_id="syscall-success"))

        assert job.state.log_position == LogPosition(opening_position + 3)
        record = job.state.operations.require(operation_id)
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
        assert job.state.operations.of_code_run(claim_id) == (record,)
        assert job.state.operations.of_context(job.context_id) == (record,)


@pytest.mark.anyio
async def test_an_illegal_transition_is_refused_before_anything_is_appended(
    tmp_path: Path,
) -> None:
    """COST-INDEX-004: each illegal command is refused with the log unchanged."""

    async with _open(tmp_path, "illegal") as job:
        assert isinstance(job.origin, CodeRunOperationOrigin)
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
        assert (
            job.state.operations.require(operation_id).phase is OperationPhase.SETTLED
        )


@pytest.mark.anyio
async def test_a_step_holds_one_decision_and_a_second_one_is_refused(
    tmp_path: Path,
) -> None:
    """COST-INDEX-006: the decision operation of a Step has one authority."""

    async with _open_legacy(tmp_path, "one-decision") as job:
        step_id = _active_step_id(job)
        decision_id = _decision_operation_id(step_id)

        await job.commit(
            _request_command(
                job,
                operation_id=decision_id,
                command_id="decision-request",
                name="model.infer",
            )
        )
        decision = job.state.operations.decision_of(step_id)
        assert decision is not None
        assert decision.operation_id == decision_id

        await _refuses_and_appends_nothing(
            job,
            _request_command(
                job,
                operation_id=_sandbox_operation_id(step_id, 7),
                command_id="second-decision-request",
                name="model.infer",
                occurred_at=102.0,
            ),
            error_type=ContextCommandRefused,
            match="decision OperationId derived from its Step",
        )
        assert job.state.operations.decision_of(step_id) is decision
        await job.commit(
            _request_command(
                job,
                operation_id=_sandbox_operation_id(step_id, 8),
                command_id="request-after-second-decision-refusal",
            )
        )


@pytest.mark.anyio
async def test_every_query_lists_operations_in_the_order_they_were_requested(
    tmp_path: Path,
) -> None:
    """COST-INDEX-005: recorded order is request order, not identity order."""

    async with _open(tmp_path, "recorded-order") as job:
        assert isinstance(job.origin, CodeRunOperationOrigin)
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

        operations = job.state.operations
        assert (
            tuple(record.operation_id for record in operations.of_code_run(claim_id))
            == requested
        )
        assert (
            tuple(
                record.operation_id for record in operations.of_context(job.context_id)
            )
            == requested
        )
        assert (
            tuple(record.operation_id for record in operations.operations) == requested
        )
