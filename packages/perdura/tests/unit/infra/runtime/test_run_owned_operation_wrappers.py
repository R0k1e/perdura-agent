"""Run aggregation validates its source and releases admission for external I/O."""

from dataclasses import dataclass, field, replace

import anyio
import pytest
from helpers.native_run_communication import FamilyContext
from helpers.native_run_operation_boundary import NativeProviderContext
from helpers.prepared_communication import prepared_channel
from helpers.run_canonical_code import canonical_source_executor
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.plugin_operations import PluginExternalSearchRequest
from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
    PluginOperation,
)
from perdura.abi.execution.syscall import SyscallName, SyscallRequest
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import ChannelOperation, IMSessionBindingStatus
from perdura.abi.plugin.resource import MediaType
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.work_result_files import SubmissionFile
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    StepId,
)


async def _interaction(executor, operation, arguments):
    context = NativeProviderContext(executor)
    prepared = await executor.prepare_interaction(operation, arguments, context)
    try:
        await context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()


def _record_call(executor, ports, name, arguments):
    source = ports.state.operations.require(executor.operation_id)
    ports.state = ports.state.model_copy(
        update={
            "operations": ports.state.operations.model_copy(
                update={
                    "operations": tuple(
                        item.model_copy(
                            update={
                                "request": SyscallRequest(
                                    name=SyscallName(name),
                                    result_authority=MessageAuthority.RUNTIME,
                                    arguments=arguments,
                                )
                            }
                        )
                        if item.operation_id == source.operation_id
                        else item
                        for item in ports.state.operations.operations
                    ),
                }
            ),
        }
    )


def test_sync_binding_and_owned_delivery_read_without_admission_lock(tmp_path):
    executor, _ = canonical_source_executor(tmp_path, ("pass",))
    binding = executor.im_session_binding(
        platform="provider", name="session", chat_id="room"
    )
    assert binding.status is IMSessionBindingStatus.DISCOVERED
    assert (
        executor.owned_message_delivery(channel_id="unknown", identity="unposted")
        is None
    )


@pytest.mark.parametrize("identity", ["run", "step"])
def test_sync_read_refuses_foreign_source_owner(tmp_path, identity):
    executor, _ = canonical_source_executor(tmp_path, ("pass",))
    foreign = (
        replace(executor, origin_run_id=RunId("foreign"))
        if identity == "run"
        else replace(executor, origin_step_id=StepId("stale"))
    )
    with pytest.raises(ContextAccessDenied):
        foreign.im_session_binding(platform="provider", name="session", chat_id="room")


async def test_channel_rejects_changed_arguments_before_reading_or_publishing(tmp_path):
    executor, ports = canonical_source_executor(tmp_path, ("pass",))
    _record_call(
        executor,
        ports,
        "communication.channel.send",
        {"channel_id": "one", "text": "approved"},
    )
    with pytest.raises(ContextAccessDenied):
        await prepared_channel(
            executor,
            "communication.channel.send",
            {"channel_id": "one", "text": "changed"},
        )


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
    tmp_path,
):
    executor, _ = canonical_source_executor(tmp_path, ("pass",))
    crossing = PublicationCrossing(executor.coordinator)
    prepared = replace(
        executor,
        services=replace(
            executor.services, submission_files=crossing, resources=crossing
        ),
    )
    (attachment,) = await prepared.stage_attachments(("/output.txt",))
    assert attachment.resource_id == ResourceId("registered")
    assert crossing.read_paths == ["/output.txt"]
    assert crossing.resources == [b"immutable output"]


async def test_plugin_requires_its_recorded_name_before_delegation(tmp_path):
    executor, ports = canonical_source_executor(tmp_path, ("pass",))
    _record_call(executor, ports, PluginOperation.LIST.value, {})
    with pytest.raises(ContextAccessDenied):
        await executor.prepare_plugin(
            PluginOperation.SEARCH,
            PluginExternalSearchRequest(query="different"),
            NativeProviderContext(executor),
        )


@dataclass
class _ClosedSubscription:
    reason: str

    async def receive(self) -> LogPosition:
        raise AssertionError(self.reason)

    async def aclose(self) -> None:
        return None


@dataclass
class ReducerPorts:
    family: FamilyContext
    coordinator: ContextAdmissionCoordinator

    async def get_message(self, context_id, message_id):
        raise AssertionError("These wrappers do not read webhook binding facts")

    def resident_state(self, context_id):
        if context_id != self.family.context_id:
            raise ValueError("Unknown Context")
        return self.family.state

    async def current(self, caller):
        return (await self.snapshot(caller)).current_view()

    async def snapshot(self, caller):
        self.coordinator.require_held()
        return self.resident_state(caller.context_id)

    async def preparation_state(self, caller):
        return await self.snapshot(caller)

    async def submit(self, caller, command):
        self.coordinator.require_held()
        return await self.family.submit(command)

    async def submit_held(self, context_id, command, *, deadline):
        self.coordinator.require_held()
        return await self.family.submit(command)

    def subscribe(self, context_id):
        del context_id
        return _ClosedSubscription("Immediate Channel operations cannot wait")


async def test_channel_wrapper_commits_native_origin_and_tracks_actual_message(
    tmp_path,
):
    executor, source_ports = canonical_source_executor(tmp_path, ("pass",))
    channel_id = operator_channel_id(executor.context_id)
    arguments = {"channel_id": channel_id, "text": "Native aggregate send"}
    _record_call(executor, source_ports, ChannelOperation.SEND.value, arguments)
    family = FamilyContext(source_ports.state)
    family.state = family.state.model_copy(
        update={
            "record": family.state.record.model_copy(
                update={"opened_message_id": MessageId("opened")}
            )
        }
    )
    ports = ReducerPorts(family, executor.coordinator)
    prepared = replace(executor, contexts=ports, access=ports, commands=ports)
    result = await prepared_channel(prepared, ChannelOperation.SEND.value, arguments)
    posted = family.state.communication.posted_message(result["message_id"])
    assert posted.origin.context_id == prepared.context_id
    assert posted.origin.run_id == prepared.run_id
    assert posted.origin.step_id == prepared.step_id
    assert prepared.committed_message_ids == (posted.message_id,)


@dataclass
class WaitingPorts(ReducerPorts):
    subscribed: bool = False
    closed: bool = False
    waiting: anyio.Event = field(default_factory=anyio.Event)

    def subscribe(self, context_id):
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
    tmp_path,
):
    executor, source_ports = canonical_source_executor(tmp_path, ("pass",))
    family = FamilyContext(source_ports.state)
    family.state = family.state.model_copy(
        update={
            "record": family.state.record.model_copy(
                update={"opened_message_id": MessageId("opened")}
            )
        }
    )
    ports = WaitingPorts(family, executor.coordinator)
    prepared = replace(executor, contexts=ports, access=ports, commands=ports)
    create_arguments = {
        "channel_id": operator_channel_id(executor.context_id),
        "title": "Continue?",
    }
    _record_call(
        prepared,
        family,
        InteractionOperation.REQUEST_CONFIRMATION.value,
        create_arguments,
    )
    request = await _interaction(
        prepared, InteractionOperation.REQUEST_CONFIRMATION, create_arguments
    )
    get_arguments = {**request, "settle_seconds": None}
    _record_call(prepared, family, InteractionOperation.GET.value, get_arguments)
    async with anyio.create_task_group() as group:
        group.start_soon(
            _interaction, prepared, InteractionOperation.GET, get_arguments
        )
        await ports.waiting.wait()
        async with executor.coordinator.hold():
            assert ports.subscribed
        group.cancel_scope.cancel()
    assert ports.closed
