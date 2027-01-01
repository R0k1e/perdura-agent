"""Run aggregation validates its source and releases admission for external I/O."""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    CodeCallPorts,
    communication_services,
    open_code_call_context,
)
from helpers.recorded_call_operations import with_call
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.plugin_operations import PluginExternalSearchRequest
from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
    PluginOperation,
)
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.abi.plugin.channel import ChannelOperation, IMSessionBindingStatus
from perdura.abi.plugin.resource import MediaType
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.work_result_files import SubmissionFile
from perdura.infra.runtime.execution.run_owned_operations import RunOwnedOperations
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.rows import MESSAGE
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
)


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


async def _call(
    context: CodeCallContext,
    name: str,
    arguments: dict[str, object],
    **services: object,
) -> RunOwnedOperations:
    """The operations of one recorded call of code."""

    record = await context.records_call(name, arguments, phase=OperationPhase.EXECUTING)
    return context.executor(record, services=communication_services(context) | services)


async def _prepared(executor, prepared_by, operation, arguments):
    ports = CodeCallPorts(executor)
    prepared = await prepared_by(operation, arguments, ports)
    try:
        await ports.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        return await prepared.invoke(ports)
    finally:
        prepared.close()


async def test_sync_binding_and_owned_delivery_read_without_admission_lock(
    context: CodeCallContext,
):
    executor = await _call(context, ChannelOperation.SEND.value, {})
    binding = executor.messaging.im_session_binding(
        platform="provider", name="session", chat_id="room"
    )
    assert binding.status is IMSessionBindingStatus.DISCOVERED
    assert (
        executor.messaging.owned_message_delivery(
            channel_id="unknown", identity="unposted"
        )
        is None
    )


@pytest.mark.parametrize("identity", ["operation", "origin"])
async def test_sync_read_refuses_foreign_source_owner(
    context: CodeCallContext, identity
):
    executor = await _call(context, ChannelOperation.SEND.value, {})
    foreign = (
        with_call(executor, operation_id=OperationId("foreign"))
        if identity == "operation"
        else with_call(
            executor,
            operation_origin=CodeRunOperationOrigin(
                claim_message_id=MessageId("stale")
            ),
        )
    )
    with pytest.raises(ContextAccessDenied):
        foreign.messaging.im_session_binding(
            platform="provider", name="session", chat_id="room"
        )


async def test_channel_rejects_changed_arguments_before_reading_or_publishing(
    context: CodeCallContext,
):
    executor = await _call(
        context,
        "communication.channel.send",
        {"channel_id": "one", "text": "approved"},
    )
    with pytest.raises(ContextAccessDenied):
        await _prepared(
            executor,
            executor.prepare_host_operation,
            ChannelOperation.SEND,
            {"channel_id": "one", "text": "changed"},
        )
    assert context.commands == []


@dataclass
class PublicationCrossing:
    coordinator: ContextAdmissionCoordinator
    read_paths: list[str] = field(default_factory=list)
    resources: list[bytes] = field(default_factory=list)

    async def read_held(self, caller: ContextCaller, path: str) -> SubmissionFile:
        self.coordinator.require_held()
        self.read_paths.append(path)
        return SubmissionFile(
            name="output.txt",
            content=b"immutable output",
            media_type=MediaType("text/plain"),
        )

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        async with self.coordinator.hold():
            self.resources.append(data)
        return ResourceId("registered")

    async def materialize_path(self, resource_id: ResourceId) -> str:
        return f"/resources/{resource_id}"


async def test_attachment_reads_release_the_hold_for_resource_registration(
    context: CodeCallContext,
):
    crossing = PublicationCrossing(context.coordinator)
    executor = await _call(
        context,
        ChannelOperation.SEND.value,
        {},
        submission_files=crossing,
        resources=crossing,
    )
    (attachment,) = await executor.stage_attachments(("/output.txt",))
    assert attachment.resource_id == ResourceId("registered")
    assert crossing.read_paths == ["/output.txt"]
    assert crossing.resources == [b"immutable output"]


async def test_plugin_requires_its_recorded_name_before_delegation(
    context: CodeCallContext,
):
    executor = await _call(context, PluginOperation.LIST.value, {})
    with pytest.raises(ContextAccessDenied):
        await executor.prepare_host_operation(
            PluginOperation.SEARCH,
            PluginExternalSearchRequest(query="different"),
            CodeCallPorts(executor),
        )


async def test_channel_wrapper_commits_native_origin_and_tracks_actual_message(
    context: CodeCallContext,
):
    arguments = {
        "channel_id": operator_channel_id(context.context_id),
        "text": "Native aggregate send",
    }
    executor = await _call(context, ChannelOperation.SEND.value, arguments)
    result = await _prepared(
        executor, executor.prepare_host_operation, ChannelOperation.SEND, arguments
    )
    posted = await context.rows(
        lambda rows: rows.get(MESSAGE, str(result["message_id"]))
    )
    assert posted.code_run_id == str(context.claim.code_run_id)
    assert executor.call.committed_message_ids == (posted.message_id,)


@dataclass
class _Waiting:
    """A subscription to a Context that nothing advances."""

    subscribed: bool = False
    closed: bool = False
    waiting: anyio.Event = field(default_factory=anyio.Event)

    def subscribe(self, context_id):
        del context_id
        self.subscribed = True
        return self

    async def receive(self) -> LogPosition:
        self.waiting.set()
        await anyio.sleep_forever()
        raise AssertionError("An unanswered interaction cannot spontaneously settle")

    async def aclose(self):
        await anyio.lowlevel.checkpoint()
        self.closed = True


async def test_interaction_wait_releases_admission_and_shields_subscription_close(
    context: CodeCallContext,
):
    create_arguments = {
        "channel_id": operator_channel_id(context.context_id),
        "title": "Continue?",
    }
    create = await _call(
        context, InteractionOperation.REQUEST_CONFIRMATION.value, create_arguments
    )
    request = await _prepared(
        create,
        create.prepare_host_operation,
        InteractionOperation.REQUEST_CONFIRMATION,
        create_arguments,
    )
    waits = _Waiting()
    context.subscribe = waits.subscribe
    get_arguments = {**request, "settle_seconds": None}
    get = await _call(context, InteractionOperation.GET.value, get_arguments)
    async with anyio.create_task_group() as group:
        group.start_soon(
            _prepared,
            get,
            get.prepare_host_operation,
            InteractionOperation.GET,
            get_arguments,
        )
        await waits.waiting.wait()
        async with context.coordinator.hold():
            assert waits.subscribed
        group.cancel_scope.cancel()
    assert waits.closed
