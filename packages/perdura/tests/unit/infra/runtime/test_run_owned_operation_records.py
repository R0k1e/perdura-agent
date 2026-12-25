"""Native operation adapters retain exact owners and event-driven completion reads.

The ports below are one real Context store. They do not prove Host admission,
which has its own acceptance boundary.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    installed_runtime,
    open_code_call_context,
    records_shell_handle,
)
from perdura.abi.execution.run_owned_operations import OperationOperation, WorkOperation
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.execution.work_operations import WorkListRequest
from perdura.abi.json import JsonObject
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithResult,
    HandleOperationSubmission,
    ShellInvocationIdentity,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.rows import OPERATION, WORK_ITEM
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.operation.handle_identity import handle_public_identity
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from pydantic import TypeAdapter


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


class _Advances:
    """What a reader subscribes to, with what happens as it does."""

    def __init__(self, context: CodeCallContext) -> None:
        self.context = context
        self.subscribed = False
        self.closed = False
        self.receiving = anyio.Event()
        self.on_subscribe: Callable[[], Awaitable[None]] | None = None
        self.block_receive = False
        context.subscribe = self.subscribe

    def subscribe(self, context_id: ContextId) -> "_Advances":
        assert context_id == self.context.context_id
        self.subscribed = True
        if self.on_subscribe is not None:
            happens, self.on_subscribe = self.on_subscribe, None
            read = self.context.read

            async def after(context_id, question):
                self.context.read = read
                await happens()
                return await read(context_id, question)

            self.context.read = after
        return self

    async def receive(self) -> LogPosition:
        self.receiving.set()
        if self.block_receive:
            await anyio.sleep_forever()
        raise AssertionError("A completion committed at subscribe must be caught up")

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed = True


async def fixture(
    context: CodeCallContext, *, read_arguments: JsonObject | None = None
):
    producer, target, identity = await records_shell_handle(context, "target")
    call = await context.records_call(
        OperationOperation.RESULT_READ.value,
        {"operation_id": "target", "settle_seconds": None}
        if read_arguments is None
        else read_arguments,
        phase=OperationPhase.EXECUTING,
    )
    executor = replace(
        context.executor(call, services={"configurations": installed_runtime(context)}),
        clock=lambda: OccurredAt(target.requested_at),
        deadline_factory=lambda: create_local_deadline(10),
    )
    return executor, producer, target, identity


def _completion(
    identity: ShellInvocationIdentity, result: object = "done"
) -> HandleCompletionWithResult:
    return HandleCompletionWithResult(
        operation_id=OperationId("target"),
        identity=identity,
        operation="shell.invocation",
        status=OperationOutcome.SUCCEEDED,
        result=SyscallResult(value=result),
    )


async def _operations(context: CodeCallContext) -> tuple[NativeOperationRecord, ...]:
    return await context.rows(lambda rows: rows.all(OPERATION))


@pytest.mark.anyio
@pytest.mark.parametrize("settle_seconds", [30.0, None])
async def test_operation_read_catches_completion_between_first_read_and_subscription(
    context: CodeCallContext,
    settle_seconds,
):
    arguments = {"operation_id": "target", "settle_seconds": settle_seconds}
    executor, _producer, target, _identity = await fixture(
        context, read_arguments=arguments
    )
    advances = _Advances(context)

    async def settles() -> None:
        # The reader holds admission here, so the fact is committed beside it.
        await context.held.returns(target, {"answer": 42})

    advances.on_subscribe = settles
    result = await executor.operation(
        OperationOperation.RESULT_READ,
        arguments,
    )
    assert result == {
        "kind": "succeeded",
        "result": {"value": {"answer": 42}, "committed_message_ids": []},
    }
    assert advances.subscribed and advances.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mismatch", ["identity", "operation", "run", "context", "origin"]
)
async def test_handle_completion_rejects_a_different_recorded_owner_or_request(
    context: CodeCallContext, mismatch
):
    executor, _producer, target, identity = await fixture(context)
    if mismatch == "run":
        # A stored call of code has no Run owner to differ: the record refuses one.
        with pytest.raises(ValueError, match="cannot claim a Run owner"):
            NativeOperationRecord.model_validate(
                target.model_dump() | {"run_id": RunId("foreign")}
            )
        return
    changes = {
        "context": {"context_id": ContextId("foreign")},
        "origin": {
            "origin": CodeRunOperationOrigin(claim_message_id=MessageId("foreign"))
        },
    }
    if mismatch in changes:
        changed = target.model_copy(update=changes[mismatch])
        await context.held.store.step(lambda tx: tx.put(changed))
    completion = HandleCompletionWithResult(
        operation_id=target.operation_id,
        identity=identity.model_copy(update={"invocation_id": "foreign"})
        if mismatch == "identity"
        else identity,
        operation="wrong" if mismatch == "operation" else "shell.invocation",
        status=OperationOutcome.SUCCEEDED,
        result=SyscallResult(value="done"),
    )
    held = await _operations(context)
    with pytest.raises(ContextAccessDenied):
        await executor.complete_handle_operation(completion)
    assert await _operations(context) == held


@pytest.mark.anyio
async def test_completion_uses_recorded_pending_operation_after_source_step_has_ended(
    context: CodeCallContext,
):
    executor, producer, target, identity = await fixture(context)
    source = await context.held.call(producer.operation_id)
    await context.held.returns(source)
    await context.held.ends(context.claim)
    await executor.complete_handle_operation(_completion(identity))
    settled = await context.held.call(target.operation_id)
    assert settled.outcome is OperationOutcome.SUCCEEDED
    assert settled.result == SyscallResult(value="done")
    assert settled.context_id == executor.context_id
    assert handle_public_identity(settled) == identity


@pytest.mark.anyio
async def test_result_read_rejects_arguments_different_from_its_recording(
    context: CodeCallContext,
):
    executor, *_ = await fixture(context)
    advances = _Advances(context)
    with pytest.raises(ContextAccessDenied):
        await executor.operation(
            OperationOperation.RESULT_READ,
            {"operation_id": "foreign", "settle_seconds": None},
        )
    assert advances.subscribed is False


@pytest.mark.anyio
async def test_result_wait_closes_its_subscription_when_cancelled(
    context: CodeCallContext,
):
    executor, *_ = await fixture(context)
    advances = _Advances(context)
    advances.block_receive = True
    async with anyio.create_task_group() as group:
        group.start_soon(
            executor.operation,
            OperationOperation.RESULT_READ,
            {"operation_id": "target", "settle_seconds": None},
        )
        await advances.receiving.wait()
        group.cancel_scope.cancel()
    assert advances.closed


async def _submits(
    producer: RunOwnedOperationExecutor,
    operation_id: str,
    identity: ShellInvocationIdentity,
    **submitted: object,
) -> None:
    await producer.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=OperationId(operation_id),
            identity=identity,
            operation="shell.invocation",
            **submitted,
        )
    )


@pytest.mark.anyio
async def test_handle_submission_keeps_exact_owner_and_invoking_tool(
    context: CodeCallContext,
):
    _executor, producer, _target, identity = await fixture(context)
    producer = replace(producer, clock=lambda: OccurredAt(1000))
    await _submits(producer, "new-handle", identity, timeout_seconds=5)
    record = await context.held.call(OperationId("new-handle"))
    source = await context.held.call(producer.operation_id)
    assert record.context_id == producer.context_id
    assert record.run_id is None
    assert record.origin == producer.operation_origin
    assert record.request.tool_name == source.request.tool_name
    assert record.deadline_at == OccurredAt(1005)
    assert record.request.arguments == {"identity": identity.model_dump(mode="json")}
    assert record.phase is OperationPhase.EXECUTING


@pytest.mark.anyio
async def test_submission_retry_uses_its_committed_request_time(
    context: CodeCallContext,
):
    _executor, producer, _target, identity = await fixture(context)
    await _submits(producer, "queued", identity, timeout_seconds=None, defer_start=True)
    committed = await context.held.call(OperationId("queued"))
    assert committed.phase is OperationPhase.REQUEST_COMMITTED
    later = replace(producer, clock=lambda: OccurredAt(committed.requested_at + 50))
    await _submits(later, "queued", identity, timeout_seconds=None)
    started = await context.held.call(OperationId("queued"))
    assert started.requested_at == committed.requested_at
    assert started.phase is OperationPhase.EXECUTING


@pytest.mark.anyio
async def test_work_family_requires_its_exact_recorded_call_before_reading(
    context: CodeCallContext,
):
    executor, *_ = await fixture(context)
    request = WorkListRequest(include_terminal=True)
    ctx = SimpleNamespace(instance_id=LOCAL_INSTANCE_ID, run_owned_operations=executor)
    with pytest.raises(ContextAccessDenied):
        await executor.prepare_work(WorkOperation.LIST, request, ctx)
    call = await context.records_call(
        WorkOperation.LIST.value,
        {"include_terminal": True},
        phase=OperationPhase.EXECUTING,
    )
    executor = context.executor(call)
    ctx = SimpleNamespace(instance_id=LOCAL_INSTANCE_ID, run_owned_operations=executor)
    prepared = await executor.prepare_work(WorkOperation.LIST, request, ctx)
    listed = TypeAdapter(JsonObject).validate_python(await prepared.invoke(ctx))
    items = TypeAdapter(list[JsonObject]).validate_python(listed["items"])
    assert tuple(item["work_item_id"] for item in items) == tuple(
        item.work_item_id
        for item in await context.rows(lambda rows: rows.all(WORK_ITEM))
    )


@pytest.mark.anyio
async def test_operation_result_read_projects_the_owned_durable_result(
    context: CodeCallContext,
):
    arguments = {"operation_id": "target"}
    executor, producer, _target, identity = await fixture(
        context, read_arguments=arguments
    )
    await producer.complete_handle_operation(_completion(identity, {"answer": 42}))
    advances = _Advances(context)
    result = await executor.operation(OperationOperation.RESULT_READ, arguments)
    assert result == {
        "kind": "succeeded",
        "result": {"value": {"answer": 42}, "committed_message_ids": []},
    }
    assert advances.subscribed is False


@pytest.mark.anyio
async def test_a_running_operation_outlasting_the_window_reports_pending(
    context: CodeCallContext,
):
    arguments = {"operation_id": "target", "settle_seconds": 0.01}
    executor, *_ = await fixture(context, read_arguments=arguments)
    advances = _Advances(context)
    advances.block_receive = True
    result = await executor.operation(OperationOperation.RESULT_READ, arguments)
    assert result is None
    assert advances.subscribed and advances.closed


@pytest.mark.anyio
async def test_a_running_operation_without_a_window_never_subscribes(
    context: CodeCallContext,
):
    arguments = {"operation_id": "target"}
    executor, *_ = await fixture(context, read_arguments=arguments)
    advances = _Advances(context)
    result = await executor.operation(OperationOperation.RESULT_READ, arguments)
    assert result is None
    assert advances.subscribed is False
    assert advances.closed is False


@pytest.mark.anyio
async def test_a_deferred_handle_submission_stays_unstarted_until_its_start_is_recorded(
    context: CodeCallContext,
):
    _executor, producer, _target, identity = await fixture(context)
    await _submits(
        producer, "queued-handle", identity, timeout_seconds=5, defer_start=True
    )
    queued = OperationId("queued-handle")
    assert (await context.held.call(queued)).phase is OperationPhase.REQUEST_COMMITTED
    await producer.record_handle_operation_started(queued)
    assert (await context.held.call(queued)).phase is OperationPhase.EXECUTING

    # An operation that already started cannot be started a second time.
    with pytest.raises(ContextAccessDenied):
        await producer.record_handle_operation_started(queued)


@pytest.mark.anyio
async def test_a_context_handle_completion_settles_an_operation_no_run_recorded(
    context: CodeCallContext,
):
    """A native CodeRun records no Run; cancelling its Handle still settles it."""

    executor, _producer, target, identity = await fixture(context)
    assert target.run_id is None
    await executor.complete_context_handle_operation(_completion(identity))
    settled = await context.held.call(target.operation_id)
    assert settled.outcome is OperationOutcome.SUCCEEDED
