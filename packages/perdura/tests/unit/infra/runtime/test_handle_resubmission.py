"""A Handle submission made again keeps the request an earlier one recorded."""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    open_code_call_context,
)
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithResult,
    HandleOperationSubmission,
    ShellInvocationIdentity,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.rows import MESSAGE, OPERATION
from perdura.primitive.identities import OccurredAt, OperationId

QUEUED = OperationId("queued")


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


async def _queued(
    context: CodeCallContext,
) -> tuple[RunOwnedOperationExecutor, HandleOperationSubmission]:
    """A deferred submission, and the same call reading a later clock."""

    call = await context.records_call(
        "shell.spawn", {"command": ["true"]}, phase=OperationPhase.EXECUTING
    )
    producer = context.executor(call)
    submission = HandleOperationSubmission(
        operation_id=QUEUED,
        identity=ShellInvocationIdentity(
            invocation_id="queued", session_id="session", command=("true",)
        ),
        operation="shell.invocation",
        timeout_seconds=600,
        defer_start=True,
    )
    await producer.submit_handle_operation(submission)
    recorded = await context.held.call(QUEUED)
    later = replace(producer, clock=lambda: OccurredAt(recorded.requested_at + 50))
    return later, submission


async def _written(context: CodeCallContext) -> tuple[object, ...]:
    return await context.rows(lambda rows: (rows.all(OPERATION), rows.all(MESSAGE)))


@pytest.mark.anyio
async def test_a_deferred_submission_made_again_starts_what_was_recorded(
    context: CodeCallContext,
):
    later, submission = await _queued(context)
    recorded = await context.held.call(QUEUED)
    held = await _written(context)
    await later.submit_handle_operation(submission)
    assert await _written(context) == held

    await later.submit_handle_operation(
        submission.model_copy(update={"defer_start": False})
    )
    started = await context.held.call(QUEUED)
    assert started.phase is OperationPhase.EXECUTING
    assert started.requested_at == recorded.requested_at
    assert started.deadline_at == recorded.deadline_at


@pytest.mark.anyio
@pytest.mark.parametrize("ended", [False, True])
async def test_a_submission_made_again_after_the_start_writes_nothing(
    context: CodeCallContext, ended: bool
):
    later, submission = await _queued(context)
    await later.record_handle_operation_started(QUEUED)
    if ended:
        await later.complete_handle_operation(
            HandleCompletionWithResult(
                operation_id=QUEUED,
                identity=submission.identity,
                operation="shell.invocation",
                status=OperationOutcome.SUCCEEDED,
                result={"value": "done"},
            )
        )
    held = await _written(context)
    for defer_start in (True, False):
        await later.submit_handle_operation(
            submission.model_copy(update={"defer_start": defer_start})
        )
    assert await _written(context) == held


@pytest.mark.anyio
@pytest.mark.parametrize("changed", ["timeout", "identity"])
async def test_a_submission_that_changes_the_recorded_request_is_refused(
    context: CodeCallContext, changed: str
):
    later, submission = await _queued(context)
    changes = {
        "timeout": {"timeout_seconds": 601},
        "identity": {
            "identity": submission.identity.model_copy(
                update={"invocation_id": "another"}
            )
        },
    }
    held = await _written(context)
    with pytest.raises(ContextAccessDenied):
        await later.submit_handle_operation(
            submission.model_copy(update={**changes[changed], "defer_start": False})
        )
    assert await _written(context) == held
