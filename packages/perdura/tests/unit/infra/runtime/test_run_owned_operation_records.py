"""Native operation adapters retain exact owners and event-driven completion reads.

The ports below isolate this adapter. They do not prove Host admission or SQLite
receipts, which have their own acceptance boundaries.
"""

from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import anyio
import pytest
from helpers.native_handle_result import bind_handle_runtime, native_handle_result
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.run_owned_operations import OperationOperation, WorkOperation
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.work_operations import WorkListRequest
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithResult,
    HandleOperationSubmission,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from pydantic import TypeAdapter


def _record(state, identity, *, operation_id, result=None, run_id=None):
    original = state.operations.require(operation_id)
    assert original.request.arguments == {"identity": identity.model_dump(mode="json")}
    return original.model_copy(
        update={
            "run_id": run_id or original.run_id,
            "phase": OperationPhase.EXECUTING
            if result is None
            else OperationPhase.SETTLED,
            "outcome": None if result is None else OperationOutcome.SUCCEEDED,
            "result": result,
            "terminal_message_id": None if result is None else MessageId("settled"),
            "terminal_at": None
            if result is None
            else OccurredAt(original.requested_at + 1),
        }
    )


@dataclass
class Ports:
    boundary: NativeRunOperationBoundary
    commands: list[Command] = field(default_factory=list)
    subscribed: bool = False
    closed: bool = False
    on_subscribe: ContextState | None = None
    block_receive: bool = False

    @property
    def state(self) -> ContextState:
        return self.boundary.state

    @state.setter
    def state(self, state: ContextState) -> None:
        self.boundary.state = state

    @property
    def coordinator(self) -> ContextAdmissionCoordinator:
        return self.boundary.coordinator

    def resident_state(self, context_id):
        assert context_id == self.state.record.context_id
        return self.state

    async def snapshot(self, caller: ContextCaller):
        self.coordinator.require_held()
        assert caller.context_id == self.state.record.context_id
        return self.state

    async def preparation_state(self, caller: ContextCaller):
        return await self.snapshot(caller)

    async def submit(self, caller, command):
        await self.snapshot(caller)
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("appended"),),
        )

    async def submit_held(self, context_id, command, *, deadline):
        self.coordinator.require_held()
        assert context_id == self.state.record.context_id
        self.commands.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("appended"),),
        )

    def subscribe(self, context_id):
        assert context_id == self.state.record.context_id
        self.subscribed = True
        if self.on_subscribe is not None:
            self.state = self.on_subscribe
        return self

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        raise AssertionError("Handle tests cannot read unrelated secret facts")

    async def receive(self):
        if self.block_receive:
            await anyio.Event().wait()
        raise AssertionError("A completion committed at subscribe must be caught up")

    async def aclose(self):
        self.closed = True


async def fixture(tmp_path, *, read_arguments=None):
    boundary = NativeRunOperationBoundary(tmp_path)
    bind_handle_runtime(boundary)
    _producer, target, identity = await native_handle_result(
        boundary,
        source_operation_id=OperationId("handle-producer"),
        operation_id=OperationId("target"),
    )
    executor = boundary.executor(
        OperationOperation.RESULT_READ.value,
        {"operation_id": "target", "settle_seconds": None}
        if read_arguments is None
        else read_arguments,
        operation_id=OperationId("source"),
    )
    ports = Ports(boundary)
    executor = replace(
        executor,
        contexts=ports,
        access=ports,
        commands=ports,
        clock=lambda: OccurredAt(3),
        deadline_factory=lambda: create_local_deadline(10),
    )
    return executor, ports, target, identity


@pytest.mark.anyio
@pytest.mark.parametrize("settle_seconds", [30.0, None])
async def test_operation_read_catches_completion_between_first_read_and_subscription(
    tmp_path,
    settle_seconds,
):
    arguments = {"operation_id": "target", "settle_seconds": settle_seconds}
    executor, ports, target, identity = await fixture(
        tmp_path, read_arguments=arguments
    )
    settled = _record(
        ports.state,
        identity,
        operation_id=target.operation_id,
        result=SyscallResult(value={"answer": 42}),
    )
    ports.on_subscribe = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={
                    "operations": tuple(
                        settled if item.operation_id == target.operation_id else item
                        for item in ports.state.operations.operations
                    )
                }
            )
        }
    )
    result = await executor.operation(
        OperationOperation.RESULT_READ,
        arguments,
    )
    assert result == {
        "kind": "succeeded",
        "result": {"value": {"answer": 42}, "committed_message_ids": []},
    }
    assert ports.subscribed and ports.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mismatch", ["identity", "operation", "run", "context", "origin"]
)
async def test_handle_completion_rejects_a_different_recorded_owner_or_request(
    tmp_path, mismatch
):
    executor, ports, target, identity = await fixture(tmp_path)
    changes = {
        "context": {"context_id": ContextId("foreign")},
        "run": {"run_id": RunId("foreign")},
        "origin": {"origin": StepOperationOrigin(step_id=StepId("foreign"))},
    }
    if mismatch in changes:
        changed = target.model_copy(update=changes[mismatch])
        ports.state = ports.state.model_copy(
            update={
                "operations": ports.state.operations.model_copy(
                    update={
                        "operations": tuple(
                            changed
                            if item.operation_id == target.operation_id
                            else item
                            for item in ports.state.operations.operations
                        )
                    }
                )
            }
        )
    completion = HandleCompletionWithResult(
        operation_id=target.operation_id,
        identity=identity.model_copy(update={"invocation_id": "foreign"})
        if mismatch == "identity"
        else identity,
        operation="wrong" if mismatch == "operation" else "shell.invocation",
        status=OperationOutcome.SUCCEEDED,
        result=SyscallResult(value="done"),
    )
    with pytest.raises(ContextAccessDenied):
        await executor.complete_handle_operation(completion)
    assert ports.commands == []


@pytest.mark.anyio
async def test_completion_uses_recorded_pending_operation_after_source_step_has_ended(
    tmp_path,
):
    executor, ports, target, identity = await fixture(tmp_path)
    completion = HandleCompletionWithResult(
        operation_id=target.operation_id,
        identity=identity,
        operation="shell.invocation",
        status=OperationOutcome.SUCCEEDED,
        result=SyscallResult(value="done"),
    )
    await executor.complete_handle_operation(completion)
    (command,) = ports.commands
    assert command.data.operation_id == target.operation_id
    ready = command.data.visible_payload
    assert ready["context_id"] == executor.context_id
    assert ready["owner_run_id"] == executor.run_id
    assert ready["identity"] == identity.model_dump(mode="json")


@pytest.mark.anyio
async def test_result_read_rejects_arguments_different_from_its_recording(tmp_path):
    executor, ports, _target, _identity = await fixture(tmp_path)
    with pytest.raises(ContextAccessDenied):
        await executor.operation(
            OperationOperation.RESULT_READ,
            {"operation_id": "foreign", "settle_seconds": None},
        )
    assert ports.subscribed is False


@pytest.mark.anyio
async def test_result_wait_closes_its_subscription_when_cancelled(tmp_path):
    executor, initial, _target, _identity = await fixture(tmp_path)

    class WaitingPorts(Ports):
        def __init__(self):
            super().__init__(initial.boundary)
            self.receiving = anyio.Event()

        async def receive(self):
            self.receiving.set()
            await anyio.sleep_forever()

        async def aclose(self):
            await anyio.lowlevel.checkpoint()
            self.closed = True

    ports = WaitingPorts()
    executor = replace(executor, contexts=ports, access=ports, commands=ports)
    async with anyio.create_task_group() as group:
        group.start_soon(
            executor.operation,
            OperationOperation.RESULT_READ,
            {"operation_id": "target", "settle_seconds": None},
        )
        await ports.receiving.wait()
        group.cancel_scope.cancel()
    assert ports.closed


@pytest.mark.anyio
async def test_handle_submission_keeps_exact_owner_and_invoking_tool(tmp_path):
    executor, ports, _target, identity = await fixture(tmp_path)
    producer = ports.state.operations.require(OperationId("handle-producer"))
    executor = replace(
        executor, operation_id=producer.operation_id, operation_origin=producer.origin
    )
    await executor.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=OperationId("new-handle"),
            identity=identity,
            operation="shell.invocation",
            timeout_seconds=5,
        )
    )
    requested, started = ports.commands
    assert requested.data.context_id == executor.context_id
    assert requested.data.run_id == executor.run_id
    assert requested.data.origin == executor.operation_origin
    assert requested.data.deadline_at == OccurredAt(8)
    assert requested.data.request.arguments == {
        "identity": identity.model_dump(mode="json")
    }
    assert started.data.operation_id == requested.data.operation_id


@pytest.mark.anyio
async def test_submission_retry_uses_its_committed_request_time(tmp_path):
    executor, ports, target, identity = await fixture(tmp_path)
    committed = target.model_copy(update={"phase": OperationPhase.REQUEST_COMMITTED})
    ports.state = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={
                    "operations": tuple(
                        committed if item.operation_id == target.operation_id else item
                        for item in ports.state.operations.operations
                    )
                }
            )
        }
    )
    producer = ports.state.operations.require(OperationId("handle-producer"))
    executor = replace(
        executor, operation_id=producer.operation_id, operation_origin=producer.origin
    )
    await executor.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=target.operation_id,
            identity=identity,
            operation="shell.invocation",
            timeout_seconds=None,
        )
    )
    requested, started = ports.commands
    assert requested.data.occurred_at == target.requested_at
    assert started.data.operation_id == target.operation_id


@pytest.mark.anyio
async def test_work_family_requires_its_exact_recorded_call_before_reading(tmp_path):
    executor, ports, _target, _identity = await fixture(tmp_path)
    arguments = {"include_terminal": True}
    request = WorkListRequest(include_terminal=True)
    ctx = SimpleNamespace(instance_id=LOCAL_INSTANCE_ID, run_owned_operations=executor)
    with pytest.raises(ContextAccessDenied):
        await executor.prepare_work(WorkOperation.LIST, request, ctx)
    source = ports.state.operations.require(executor.operation_id).model_copy(
        update={
            "request": SyscallRequest(
                name=SyscallName(WorkOperation.LIST.value),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            )
        }
    )
    ports.state = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={
                    "operations": tuple(
                        source if item.operation_id == source.operation_id else item
                        for item in ports.state.operations.operations
                    )
                }
            )
        }
    )
    prepared = await executor.prepare_work(WorkOperation.LIST, request, ctx)
    listed = TypeAdapter(JsonObject).validate_python(await prepared.invoke(ctx))
    items = TypeAdapter(list[JsonObject]).validate_python(listed["items"])
    assert tuple(item["work_item_id"] for item in items) == tuple(
        item.work_item_id for item in ports.state.work.items
    )


@pytest.mark.anyio
async def test_operation_result_read_projects_the_owned_durable_result(tmp_path):
    arguments = {"operation_id": "target"}
    executor, ports, target, identity = await fixture(
        tmp_path, read_arguments=arguments
    )
    settled = _record(
        ports.state,
        identity,
        operation_id=target.operation_id,
        result=SyscallResult(value={"answer": 42}),
    )
    ports.state = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={
                    "operations": tuple(
                        settled if item.operation_id == target.operation_id else item
                        for item in ports.state.operations.operations
                    )
                }
            )
        }
    )
    result = await executor.operation(OperationOperation.RESULT_READ, arguments)
    assert result == {
        "kind": "succeeded",
        "result": {"value": {"answer": 42}, "committed_message_ids": []},
    }
    assert ports.subscribed is False


@pytest.mark.anyio
async def test_a_running_operation_outlasting_the_window_reports_pending(tmp_path):
    arguments = {"operation_id": "target", "settle_seconds": 0.01}
    executor, ports, _target, _identity = await fixture(
        tmp_path, read_arguments=arguments
    )
    ports.block_receive = True
    result = await executor.operation(OperationOperation.RESULT_READ, arguments)
    assert result is None
    assert ports.subscribed and ports.closed


@pytest.mark.anyio
async def test_a_running_operation_without_a_window_never_subscribes(tmp_path):
    arguments = {"operation_id": "target"}
    executor, ports, _target, _identity = await fixture(
        tmp_path, read_arguments=arguments
    )
    result = await executor.operation(OperationOperation.RESULT_READ, arguments)
    assert result is None
    assert ports.subscribed is False
    assert ports.closed is False


@pytest.mark.anyio
async def test_a_deferred_handle_submission_stays_unstarted_until_its_start_is_recorded(
    tmp_path,
):
    executor, ports, _target, identity = await fixture(tmp_path)
    producer = ports.state.operations.require(OperationId("handle-producer"))
    executor = replace(
        executor, operation_id=producer.operation_id, operation_origin=producer.origin
    )
    await executor.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=OperationId("queued-handle"),
            identity=identity,
            operation="shell.invocation",
            timeout_seconds=5,
            defer_start=True,
        )
    )
    (requested,) = ports.commands
    assert requested.data.operation_id == OperationId("queued-handle")

    committed = ports.state.operations.require(OperationId("target")).model_copy(
        update={
            "operation_id": OperationId("queued-handle"),
            "phase": OperationPhase.REQUEST_COMMITTED,
            "outcome": None,
            "result": None,
        }
    )
    ports.state = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={"operations": (*ports.state.operations.operations, committed)}
            )
        }
    )
    await executor.record_handle_operation_started(OperationId("queued-handle"))
    _, started = ports.commands
    assert started.data.operation_id == OperationId("queued-handle")

    # An operation that already started cannot be started a second time.
    ports.state = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={
                    "operations": tuple(
                        item.model_copy(update={"phase": OperationPhase.EXECUTING})
                        if item.operation_id == OperationId("queued-handle")
                        else item
                        for item in ports.state.operations.operations
                    )
                }
            )
        }
    )
    with pytest.raises(ContextAccessDenied):
        await executor.record_handle_operation_started(OperationId("queued-handle"))


@pytest.mark.anyio
async def test_a_context_handle_completion_settles_an_operation_no_run_recorded(
    tmp_path,
):
    """A native CodeRun records no Run; cancelling its Handle still settles it."""

    executor, ports, target, identity = await fixture(tmp_path)
    unowned = target.model_copy(update={"run_id": None})
    ports.state = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={
                    "operations": tuple(
                        unowned if item.operation_id == target.operation_id else item
                        for item in ports.state.operations.operations
                    )
                }
            )
        }
    )
    completion = HandleCompletionWithResult(
        operation_id=target.operation_id,
        identity=identity,
        operation="shell.invocation",
        status=OperationOutcome.SUCCEEDED,
        result=SyscallResult(value="done"),
    )
    await executor.complete_context_handle_operation(completion)
    (command,) = ports.commands
    assert command.data.operation_id == target.operation_id
