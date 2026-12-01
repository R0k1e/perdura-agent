"""Discovery custody uses the actual Instance Actor and immutable Resource owner."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.instance_administration import open_instance_administration
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMAccountPermissionIdentity,
    IMEvent,
    InboundMessageAttachment,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionRequirement,
)
from perdura.abi.plugin.resource import MediaType
from perdura.app.im_discovery_source import (
    IMDiscoverySource,
    im_discovery_resource_key,
)
from perdura.app.im_ingress_envelope import NormalizedIngressEnvelope
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.infra.persistence.instance.store_layout import instance_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.gateways import (
    REGISTER_GATEWAY_PROFILE,
    REMOVE_GATEWAY_PROFILE,
    RegisterGatewayProfile,
    RemoveGatewayProfile,
)
from perdura.kernel.instance.im_discovery_models import (
    IM_DISCOVERY_PROFILE_LIMIT,
    IMDiscoveryRecord,
    IMDiscoveryRefusalKind,
    IMDiscoveryRefused,
    im_discovery_source_key,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
    derive_resource_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)


@dataclass
class _RegistrationControl:
    fail: bool = False
    interrupt_after: int | None = None
    registered: int = 0
    expected_waiters: int = 0
    waiters: int = 0
    all_reserved: anyio.Event = field(default_factory=anyio.Event)
    release: anyio.Event = field(default_factory=anyio.Event)


@dataclass
class _ResourceAccess:
    instance: InstanceLifecycle

    def snapshot(self) -> ResourceState:
        return self.instance.state.resources

    def writable(self) -> bool:
        return True

    async def submit(self, command: Command) -> AppendReceipt:
        return await self.instance.submit_instance(command)


class _Resources(ResourceApplicationService):
    def __init__(
        self, instance: InstanceLifecycle, root: Path, control: _RegistrationControl
    ) -> None:
        super().__init__(
            scope=ResourceScope.INSTANCE,
            store=ContentAddressedResourceStore(instance_resources_root(root)),
            access=_ResourceAccess(instance),
        )
        self.control = control

    async def register(self, *, idempotency_key, data, media_type, occurred_at):
        if self.control.fail or (
            self.control.interrupt_after is not None
            and self.control.registered == self.control.interrupt_after
        ):
            raise OSError("Synthetic interruption after reservation")
        if self.control.expected_waiters:
            self.control.waiters += 1
            if self.control.waiters == self.control.expected_waiters:
                self.control.all_reserved.set()
            await self.control.release.wait()
        resource_id = await super().register(
            idempotency_key=idempotency_key,
            data=data,
            media_type=media_type,
            occurred_at=occurred_at,
        )
        self.control.registered += 1
        return resource_id


@dataclass
class _Runtime:
    instance: InstanceLifecycle
    root: Path
    control: _RegistrationControl = field(default_factory=_RegistrationControl)
    resources: _Resources = field(init=False)

    def __post_init__(self) -> None:
        self.resources = _Resources(self.instance, self.root, self.control)

    @property
    def state(self) -> InstanceState:
        return self.instance.state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        raise AssertionError("Instance-owned custody does not read a Context")

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await self.instance.submit_instance(command)

    def instance_resource_service(self) -> ResourceApplicationService:
        return self.resources

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self.instance.read_instance_command_receipt(command_id)


def _source(chat: str = "first-chat", *, attachment: bool = False):
    owner = IMProfileOwner.instance()
    identity = IMAccountPermissionIdentity(
        principal="source-account", service="https://messaging.example.test"
    )
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        owner=owner,
        platform="telegram",
        connection_name="main",
    )
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=owner,
        platform=profile.platform,
        profile_name=profile.connection_name,
        account_identity=identity.principal,
        service_identity=identity.service,
    )
    attachments = (
        (
            InboundMessageAttachment(
                name="incoming.bin",
                content_type=MediaType("application/octet-stream"),
                content=b"\x00\xffincoming bytes",
            ),
        )
        if attachment
        else ()
    )
    event = IMEvent(
        chat_id=chat,
        sender_id="source-person",
        sender_name="Person",
        text="First incoming content",
        event_id=f"event-{chat}",
        message_id=f"message-{chat}",
        source_account_identity=identity,
        attachments=attachments,
        raw={"provider_private_payload": "not retained as provider payload"},
    )
    key = im_discovery_source_key(
        account=account,
        profile_id=profile.profile_id,
        chat_id=event.chat_id,
        sender_id=event.sender_id,
        provider_key=event.provider_key,
    )
    envelope = NormalizedIngressEnvelope(
        profile=profile,
        endpoint_id=im_session_endpoint_id(
            profile.platform, profile.connection_name, chat
        ),
        source_account=account,
        idempotency_key=key,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=event.text),
        attachments=attachments,
        occurred_at=OccurredAt(10),
    )
    return profile, account, event, envelope


async def _register_profile(runtime: _Runtime, profile: GatewayProfile) -> None:
    await runtime.submit_instance(
        Command(
            command_id=CommandId(f"profile:{profile.profile_id}"),
            name=REGISTER_GATEWAY_PROFILE,
            data=RegisterGatewayProfile(
                profile=profile,
                message_id=MessageId(f"profile:{profile.profile_id}"),
                occurred_at=OccurredAt(1),
            ),
        )
    )


def _context_commit(record: IMDiscoveryRecord) -> tuple[CommandId, AppendReceipt]:
    """The external Context writer's exact replay command and successful receipt."""
    command = derive_ingress_command_id(record.header.source_key, POST_MESSAGE)
    return command, AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(derive_message_id(command, 0),),
    )


@pytest.mark.anyio
async def test_discovery_resources_roundtrip_without_raw_and_freeze_redelivery_time(
    tmp_path: Path,
) -> None:
    profile, _account, event, envelope = _source(attachment=True)
    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        await _register_profile(runtime, profile)
        before = {record.resource_id for record in runtime.state.resources.records}
        service = IMDiscoverySource(runtime)
        retained = await service.retain(profile, event, envelope)
        assert retained is not None and retained.packet_resource_id is not None
        restored = service.read(retained)
        assert restored == envelope
        assert restored.attachments[0].content == event.attachments[0].content
        packet = runtime.resources.read(retained.packet_resource_id)
        assert b"not retained as provider payload" not in packet
        duplicate = await service.retain(
            profile,
            event,
            envelope.model_copy(update={"occurred_at": OccurredAt(1000)}),
        )
        assert duplicate == retained
        added = {
            record.resource_id for record in runtime.state.resources.records
        } - before
        assert added == {retained.packet_resource_id, *retained.attachment_resource_ids}
        command, receipt = _context_commit(retained)
        await service.consume(
            retained, ContextId("receiving-context"), command, receipt
        )
        await service.consume(
            retained, ContextId("receiving-context"), command, receipt
        )
        assert runtime.state.gateways.im_discoveries == ()
        assert (
            await service.retain(
                profile,
                event,
                envelope.model_copy(update={"occurred_at": OccurredAt(2000)}),
            )
            is None
        )
        assert {
            record.resource_id for record in runtime.state.resources.records
        } - before == added


@pytest.mark.anyio
async def test_a_reserved_discovery_resumes_after_the_instance_restarts(
    tmp_path: Path,
) -> None:
    profile, _account, event, envelope = _source(attachment=True)
    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path, _RegistrationControl(fail=True))
        await _register_profile(runtime, profile)
        before = tuple(runtime.state.resources.records)
        with pytest.raises(OSError):
            await IMDiscoverySource(runtime).retain(profile, event, envelope)
        (reserved,) = runtime.state.gateways.im_discoveries
        assert reserved.packet_resource_id is None
        assert runtime.state.resources.records == before
    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        (recovered,) = runtime.state.gateways.im_discoveries
        assert recovered == reserved
        service = IMDiscoverySource(runtime)
        retained = await service.retain(
            profile,
            event,
            envelope.model_copy(update={"occurred_at": OccurredAt(2000)}),
        )
        assert retained is not None
        assert retained.header == reserved.header
        assert service.read(retained) == envelope


@pytest.mark.anyio
async def test_concurrent_capacity_refusal_precedes_every_resource_registration(
    tmp_path: Path,
) -> None:
    profile, _account, _event, _envelope = _source()
    control = _RegistrationControl(expected_waiters=IM_DISCOVERY_PROFILE_LIMIT)
    rejected = anyio.Event()
    accepted: list[IMDiscoveryRecord] = []
    refusals: list[IMDiscoveryRefusalKind] = []
    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path, control)
        await _register_profile(runtime, profile)
        before = {record.resource_id for record in runtime.state.resources.records}

        async def preserve(index: int) -> None:
            current, _account, event, envelope = _source(f"chat-{index}")
            try:
                record = await IMDiscoverySource(runtime).retain(
                    current, event, envelope
                )
            except IMDiscoveryRefused as refusal:
                refusals.append(refusal.kind)
                rejected.set()
            else:
                assert record is not None
                accepted.append(record)

        async with anyio.create_task_group() as tasks:
            for index in range(IM_DISCOVERY_PROFILE_LIMIT + 1):
                tasks.start_soon(preserve, index)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await control.all_reserved.wait()
                await rejected.wait()
            assert (
                len(runtime.state.gateways.im_discoveries) == IM_DISCOVERY_PROFILE_LIMIT
            )
            assert {
                record.resource_id for record in runtime.state.resources.records
            } == before
            control.release.set()
        assert refusals == [IMDiscoveryRefusalKind.PROFILE_CAPACITY]
        assert len(accepted) == IM_DISCOVERY_PROFILE_LIMIT
        actual = {
            record.resource_id for record in runtime.state.resources.records
        } - before
        assert actual == {record.packet_resource_id for record in accepted}


@pytest.mark.anyio
async def test_discard_requires_the_exact_account_and_actual_write_authorization(
    tmp_path: Path,
) -> None:
    profile, account, event, envelope = _source()
    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        await _register_profile(runtime, profile)
        retained = await IMDiscoverySource(runtime).retain(profile, event, envelope)
        assert retained is not None
        with pytest.raises(PermissionError):
            await IMDiscoverySource(runtime).discard(retained, account)
        granted: list[PermissionRequirement] = []

        async def deny(requirements, *, reason):
            raise PermissionError("Synthetic authorization refusal")

        async def allow(requirements, *, reason):
            granted.extend(requirements)

        with pytest.raises(PermissionError):
            await IMDiscoverySource(runtime, authorize_discard=allow).discard(
                retained,
                account.model_copy(update={"account_identity": "different-account"}),
            )
        with pytest.raises(PermissionError):
            await IMDiscoverySource(runtime, authorize_discard=deny).discard(
                retained, account
            )
        assert runtime.state.gateways.im_discoveries == (retained,)
        await IMDiscoverySource(runtime, authorize_discard=allow).discard(
            retained, account
        )
        assert runtime.state.gateways.im_discoveries == ()
        assert (
            len(granted) == 1
            and granted[0].object == account
            and granted[0].level.value == "read_write"
        )


@pytest.mark.anyio
@pytest.mark.parametrize("discard_first", [False, True])
async def test_opposite_terminal_receipts_resolve_source_release_races(
    tmp_path: Path, discard_first: bool
) -> None:
    profile, account, event, envelope = _source()

    async def allow(requirements, *, reason):
        pass

    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        await _register_profile(runtime, profile)
        service = IMDiscoverySource(runtime, authorize_discard=allow)
        retained = await service.retain(profile, event, envelope)
        assert retained is not None
        command, receipt = _context_commit(retained)
        if discard_first:
            await service.discard(retained, account)
            await service.consume(
                retained, ContextId("receiving-context"), command, receipt
            )
        else:
            await service.consume(
                retained, ContextId("receiving-context"), command, receipt
            )
            await service.discard(retained, account)
        assert runtime.state.gateways.im_discoveries == ()
        assert await service.retain(profile, event, envelope) is None


@pytest.mark.anyio
async def test_actual_profile_configuration_removal_releases_retained_input(
    tmp_path: Path,
) -> None:
    profile, _account, event, envelope = _source()
    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        await _register_profile(runtime, profile)
        service = IMDiscoverySource(runtime)
        retained = await service.retain(profile, event, envelope)
        assert retained is not None
        assert runtime.state.plugins.configurations == ()
        resources = runtime.state.resources.records
        assert not await service.replay_available(retained)
        assert runtime.state.gateways.im_discoveries == ()
        assert runtime.state.resources.records == resources
        assert not await service.replay_available(retained)
        assert await service.retain(profile, event, envelope) is None


@pytest.mark.anyio
async def test_missing_source_without_a_terminal_receipt_is_not_silently_released(
    tmp_path: Path,
) -> None:
    profile, account, event, envelope = _source()

    async def allow(requirements, *, reason):
        pass

    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        await _register_profile(runtime, profile)
        service = IMDiscoverySource(runtime, authorize_discard=allow)
        retained = await service.retain(profile, event, envelope)
        assert retained is not None
        missing = retained.model_copy(
            update={
                "header": retained.header.model_copy(
                    update={"source_key": "never-reserved-source"}
                )
            }
        )
        command, receipt = _context_commit(missing)
        with pytest.raises(IMDiscoveryRefused) as failure:
            await service.consume(
                missing, ContextId("receiving-context"), command, receipt
            )
        assert failure.value.kind is IMDiscoveryRefusalKind.SOURCE_ENDED
        with pytest.raises(IMDiscoveryRefused) as failure:
            await service.discard(missing, account)
        assert failure.value.kind is IMDiscoveryRefusalKind.SOURCE_ENDED
        assert runtime.state.gateways.im_discoveries == (retained,)


async def _remove_profile(runtime: _Runtime, profile: GatewayProfile) -> None:
    await runtime.submit_instance(
        Command(
            command_id=CommandId(f"remove:{profile.profile_id}"),
            name=REMOVE_GATEWAY_PROFILE,
            data=RemoveGatewayProfile(
                profile_id=profile.profile_id,
                message_id=MessageId(f"remove:{profile.profile_id}"),
                occurred_at=OccurredAt(20),
            ),
        )
    )


@pytest.mark.anyio
async def test_canonical_profile_removal_proves_a_late_source_release(
    tmp_path: Path,
) -> None:
    profile, account, event, envelope = _source()

    async def allow(requirements, *, reason):
        pass

    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        await _register_profile(runtime, profile)
        service = IMDiscoverySource(runtime, authorize_discard=allow)
        retained = await service.retain(profile, event, envelope)
        assert retained is not None
        command, receipt = _context_commit(retained)
        await _remove_profile(runtime, profile)
        assert runtime.state.gateways.im_discoveries == ()
        await service.consume(
            retained, ContextId("receiving-context"), command, receipt
        )
        await service.discard(retained, account)
        assert runtime.state.gateways.im_discoveries == ()


@pytest.mark.anyio
async def test_another_retired_profile_cannot_hide_a_missing_source(
    tmp_path: Path,
) -> None:
    profile, account, event, envelope = _source()
    other = profile.model_copy(
        update={
            "profile_id": gateway_profile_id(profile.owner, profile.platform, "other"),
            "connection_name": "other",
        }
    )

    async def allow(requirements, *, reason):
        pass

    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        await _register_profile(runtime, profile)
        await _register_profile(runtime, other)
        service = IMDiscoverySource(runtime, authorize_discard=allow)
        retained = await service.retain(profile, event, envelope)
        assert retained is not None
        await _remove_profile(runtime, other)
        missing = retained.model_copy(
            update={
                "header": retained.header.model_copy(update={"source_key": "missing"})
            }
        )
        command, receipt = _context_commit(missing)
        with pytest.raises(IMDiscoveryRefused) as failure:
            await service.consume(
                missing, ContextId("receiving-context"), command, receipt
            )
        assert failure.value.kind is IMDiscoveryRefusalKind.SOURCE_ENDED
        with pytest.raises(IMDiscoveryRefused) as failure:
            await service.discard(missing, account)
        assert failure.value.kind is IMDiscoveryRefusalKind.SOURCE_ENDED
        assert runtime.state.gateways.im_discoveries == (retained,)


@pytest.mark.anyio
async def test_partial_attachment_registration_resumes_only_with_original_bytes(
    tmp_path: Path,
) -> None:
    profile, _account, event, envelope = _source()
    attachments = tuple(
        InboundMessageAttachment(
            name=f"part-{index}.bin",
            content_type=MediaType("application/octet-stream"),
            content=bytes([index]) * (index + 3),
        )
        for index in range(3)
    )
    event = event.model_copy(update={"attachments": attachments})
    envelope = envelope.model_copy(update={"attachments": attachments})
    key = envelope.idempotency_key
    expected_ids = tuple(
        derive_resource_id(im_discovery_resource_key(key, ordinal))
        for ordinal in range(4)
    )
    async with open_instance_administration(tmp_path) as instance:
        control = _RegistrationControl(interrupt_after=2)
        runtime = _Runtime(instance, tmp_path, control)
        await _register_profile(runtime, profile)
        before = {resource.resource_id for resource in runtime.state.resources.records}
        service = IMDiscoverySource(runtime)
        with pytest.raises(OSError):
            await service.retain(profile, event, envelope)
        assert control.registered == 2
        (reserved,) = runtime.state.gateways.im_discoveries
        assert reserved.packet_resource_id is None
        assert reserved.attachment_resource_ids == ()
        prefix = {
            resource.resource_id: resource
            for resource in runtime.state.resources.records
            if resource.resource_id not in before
        }
        assert set(prefix) == set(expected_ids[:2])
        assert runtime.resources.read(expected_ids[1]) == attachments[0].content
        expected_bytes = len(runtime.resources.read(expected_ids[0])) + sum(
            len(attachment.content) for attachment in attachments
        )
        assert reserved.header.reserved_bytes == expected_bytes
        with pytest.raises(ValueError):
            service.read(reserved)

    async with open_instance_administration(tmp_path) as instance:
        runtime = _Runtime(instance, tmp_path)
        service = IMDiscoverySource(runtime)
        assert runtime.state.gateways.im_discoveries == (reserved,)
        recovered = {
            resource.resource_id: resource
            for resource in runtime.state.resources.records
            if resource.resource_id not in before
        }
        assert recovered == prefix
        assert (
            sum(
                source.header.reserved_bytes
                for source in runtime.state.gateways.im_discoveries
            )
            == expected_bytes
        )
        with pytest.raises(ValueError):
            service.read(reserved)
        # The reservation contains digests and capacity, not the missing bytes.
        # Resume only by redelivering the original event's complete attachment data.
        retained = await service.retain(profile, event, envelope)
        assert retained is not None
        assert retained.header == reserved.header
        assert retained.packet_resource_id == expected_ids[0]
        assert retained.attachment_resource_ids == expected_ids[1:]
        final = {
            resource.resource_id: resource
            for resource in runtime.state.resources.records
            if resource.resource_id not in before
        }
        assert set(final) == set(expected_ids)
        assert all(final[identity] == record for identity, record in prefix.items())
        assert sum(resource.size for resource in final.values()) == expected_bytes
        assert runtime.state.gateways.im_discoveries == (retained,)
        assert retained.header.reserved_bytes == expected_bytes
        assert service.read(retained) == envelope
