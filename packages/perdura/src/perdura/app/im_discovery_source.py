"""Reserve first-message custody before publishing immutable Instance Resources."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol, Self

from perdura.abi.context import ContextLifecycle, ContextRevision
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import GatewayProfile, IMEvent, InboundMessageAttachment
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.app.im_ingress_envelope import NormalizedIngressEnvelope
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.im_discovery import (
    CONSUME_IM_DISCOVERY,
    DISCARD_IM_DISCOVERY,
    RESERVE_IM_DISCOVERY,
    RETAIN_IM_DISCOVERY,
    ConsumeIMDiscovery,
    DiscardIMDiscovery,
    ReserveIMDiscovery,
    RetainIMDiscovery,
)
from perdura.kernel.instance.im_discovery_models import (
    IMDiscoveryHeader,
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
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    CommandIdReuseDetected,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    OccurredAt,
    ResourceId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class IMDiscoverySourceRuntime(Protocol):
    @property
    def state(self) -> InstanceState: ...

    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...

    def instance_resource_service(self) -> ResourceApplicationService: ...

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...


class IMDiscoveryDiscardAuthorization(Protocol):
    async def __call__(
        self, requirements: tuple[PermissionRequirement, ...], *, reason: str
    ) -> None: ...


class IMDiscoveryAttachmentMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    content_type: MediaType


class IMDiscoverySourcePacket(BaseModel):
    """Normalized bytes-free content plus metadata for detached Resource bytes."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: int = Field(default=1, ge=1, le=1)
    envelope: NormalizedIngressEnvelope
    attachments: tuple[IMDiscoveryAttachmentMetadata, ...] = ()

    @model_validator(mode="after")
    def _require_detached_attachments(self) -> Self:
        if self.envelope.attachments:
            raise ValueError("IM discovery packet must detach attachment bytes")
        if self.envelope.source_account is None:
            raise ValueError(
                "IM discovery packet requires its authenticated source account"
            )
        return self


def im_discovery_command_id(
    source_key: IdempotencyKey, operation: CommandName
) -> CommandId:
    """One stable reservation, publication or consumption identity per source."""
    return derive_ingress_command_id(source_key, operation)


def im_discovery_resource_key(
    source_key: IdempotencyKey, ordinal: int
) -> IdempotencyKey:
    """Packet zero and ordered attachments have stable Resource identities."""
    if ordinal < 0:
        raise ValueError("IM discovery resource ordinal must be non-negative")
    return IdempotencyKey(f"{source_key}:resource:{ordinal}")


def _digest(content: bytes) -> ResourceDigest:
    return ResourceDigest(sha256(content).hexdigest())


@dataclass(frozen=True)
class IMDiscoverySource:
    runtime: IMDiscoverySourceRuntime
    authorize_discard: IMDiscoveryDiscardAuthorization | None = None

    async def retain(
        self,
        profile: GatewayProfile,
        event: IMEvent,
        envelope: NormalizedIngressEnvelope,
    ) -> IMDiscoveryRecord | None:
        """Refuse with IMDiscoveryRefused; None means this source already ended."""
        identity = event.source_account_identity
        provider_key = event.provider_key
        if identity is None:
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.PROFILE_UNAVAILABLE)
        if not provider_key or not event.chat_id or not event.sender_id:
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        account = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=profile.owner,
            platform=profile.platform,
            profile_name=profile.connection_name,
            account_identity=identity.principal,
            service_identity=identity.service,
        )
        if (
            envelope.profile != profile
            or envelope.source_account != account
            or envelope.endpoint_id
            != im_session_endpoint_id(
                profile.platform, profile.connection_name, event.chat_id
            )
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        source_key = im_discovery_source_key(
            account=account,
            profile_id=profile.profile_id,
            chat_id=event.chat_id,
            sender_id=event.sender_id,
            provider_key=provider_key,
        )
        reserve_id = im_discovery_command_id(source_key, RESERVE_IM_DISCOVERY)
        existing = next(
            (
                record
                for record in self.runtime.state.gateways.im_discoveries
                if record.header.source_key == source_key
            ),
            None,
        )
        if (
            existing is None
            and await self.runtime.read_instance_command_receipt(reserve_id) is not None
        ):
            return None
        header, packet_bytes = self._prepare(
            profile,
            event,
            envelope,
            account,
            source_key,
            provider_key,
            existing.header.occurred_at
            if existing is not None
            else envelope.occurred_at,
        )
        if existing is not None and existing.header != header:
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        context_revision = (
            existing.context_profile_revision if existing is not None else None
        )
        if existing is None:
            if profile.owner.scope is OwnerScopeKind.CONTEXT:
                owner_state = await self.runtime.snapshot(
                    ContextId(profile.owner.owner_id)
                )
                configuration = next(
                    (
                        item
                        for item in owner_state.record.declarations.plugin_configurations
                        if str(item.name) == profile.platform
                    ),
                    None,
                )
                if (
                    owner_state.record.lifecycle is not ContextLifecycle.OPEN
                    or configuration is None
                ):
                    raise IMDiscoveryRefused(IMDiscoveryRefusalKind.PROFILE_UNAVAILABLE)
                profiles = IMPluginConfig.model_validate(
                    configuration.config.values
                ).profiles
                if not any(
                    item.name == profile.connection_name
                    and item.enabled
                    and item.account_identity == identity
                    for item in profiles
                ):
                    raise IMDiscoveryRefused(IMDiscoveryRefusalKind.PROFILE_UNAVAILABLE)
                context_revision = ContextRevision(
                    context_id=owner_state.record.context_id,
                    revision=owner_state.record.revision,
                )
            try:
                await self.runtime.submit_instance(
                    Command(
                        command_id=reserve_id,
                        name=RESERVE_IM_DISCOVERY,
                        data=ReserveIMDiscovery(
                            header=header,
                            context_profile_revision=context_revision,
                            message_id=derive_message_id(reserve_id, 0),
                            occurred_at=header.occurred_at,
                        ),
                    )
                )
            except (IMDiscoveryRefused, CommandIdReuseDetected) as refusal:
                if (
                    isinstance(refusal, IMDiscoveryRefused)
                    and refusal.kind is not IMDiscoveryRefusalKind.SOURCE_CHANGED
                ):
                    raise
                winner = next(
                    (
                        record
                        for record in self.runtime.state.gateways.im_discoveries
                        if record.header.source_key == source_key
                    ),
                    None,
                )
                if winner is None:
                    if (
                        await self.runtime.read_instance_command_receipt(reserve_id)
                        is not None
                    ):
                        return None
                    raise
                recovered, recovered_bytes = self._prepare(
                    profile,
                    event,
                    envelope,
                    account,
                    source_key,
                    provider_key,
                    winner.header.occurred_at,
                )
                if recovered != winner.header:
                    raise IMDiscoveryRefused(
                        IMDiscoveryRefusalKind.SOURCE_CHANGED
                    ) from refusal
                header, packet_bytes = recovered, recovered_bytes
                context_revision = winner.context_profile_revision
        service = self.runtime.instance_resource_service()
        packet_id = await service.register(
            idempotency_key=im_discovery_resource_key(source_key, 0),
            data=packet_bytes,
            media_type=MediaType("application/vnd.perdura.im-discovery+json"),
            occurred_at=header.occurred_at,
        )
        if packet_id != derive_resource_id(im_discovery_resource_key(source_key, 0)):
            raise ValueError("IM discovery packet Resource identity changed")
        attachment_ids: list[ResourceId] = []
        for index, attachment in enumerate(envelope.attachments, start=1):
            key = im_discovery_resource_key(source_key, index)
            resource_id = await service.register(
                idempotency_key=key,
                data=attachment.content,
                media_type=attachment.content_type,
                occurred_at=header.occurred_at,
            )
            if resource_id != derive_resource_id(key):
                raise ValueError("IM discovery attachment Resource identity changed")
            attachment_ids.append(resource_id)
        retain_id = im_discovery_command_id(source_key, RETAIN_IM_DISCOVERY)
        await self.runtime.submit_instance(
            Command(
                command_id=retain_id,
                name=RETAIN_IM_DISCOVERY,
                data=RetainIMDiscovery(
                    source_key=source_key,
                    packet_resource_id=packet_id,
                    attachment_resource_ids=tuple(attachment_ids),
                    message_id=derive_message_id(retain_id, 0),
                    occurred_at=header.occurred_at,
                ),
            )
        )
        return IMDiscoveryRecord(
            header=header,
            packet_resource_id=packet_id,
            attachment_resource_ids=tuple(attachment_ids),
            context_profile_revision=context_revision,
        )

    def read(self, record: IMDiscoveryRecord) -> NormalizedIngressEnvelope:
        """Verify retained bytes and rebuild the one canonical ingress envelope."""
        if record.packet_resource_id is None:
            raise ValueError("IM discovery reservation has not published its packet")
        service = self.runtime.instance_resource_service()
        packet_bytes = service.read(record.packet_resource_id)
        if _digest(packet_bytes) != record.header.packet_digest:
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        packet = IMDiscoverySourcePacket.model_validate_json(packet_bytes)
        envelope = packet.envelope
        header = record.header
        if (
            envelope.source_account != header.account
            or envelope.profile.profile_id != header.profile_id
            or envelope.endpoint_id
            != im_session_endpoint_id(
                header.account.platform, header.account.profile_name, header.chat_id
            )
            or envelope.idempotency_key != header.source_key
            or envelope.occurred_at != header.occurred_at
            or len(packet.attachments) != len(record.attachment_resource_ids)
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        attachments: list[InboundMessageAttachment] = []
        total_bytes = len(packet_bytes)
        for metadata, resource_id, digest in zip(
            packet.attachments,
            record.attachment_resource_ids,
            header.attachment_digests,
            strict=True,
        ):
            content = service.read(resource_id)
            if _digest(content) != digest:
                raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
            total_bytes += len(content)
            attachments.append(
                InboundMessageAttachment(
                    name=metadata.name,
                    content_type=metadata.content_type,
                    content=content,
                )
            )
        if total_bytes != header.reserved_bytes:
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        return envelope.model_copy(update={"attachments": tuple(attachments)})

    async def replay_available(self, record: IMDiscoveryRecord) -> bool:
        """Read bytes only after the exact current account remains enabled."""
        current = next(
            (
                source
                for source in self.runtime.state.gateways.im_discoveries
                if source.header.source_key == record.header.source_key
            ),
            None,
        )
        if current is None:
            return False
        if (
            current.header != record.header
            or current.context_profile_revision != record.context_profile_revision
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        if current != record:
            return False
        account = record.header.account
        if account.owner.scope is OwnerScopeKind.CONTEXT:
            owner_id = ContextId(account.owner.owner_id)
            if self.runtime.state.contexts.tombstone(owner_id) is not None:
                await self._release_removed(record)
                return False
            entry = self.runtime.state.contexts.entry(owner_id)
            if entry is None or entry.phase is not ContextProvisioningPhase.READY:
                return False
            owner = await self.runtime.snapshot(owner_id)
            if owner.record.lifecycle is not ContextLifecycle.OPEN:
                return False
            configurations = owner.record.declarations.plugin_configurations
        else:
            configurations = self.runtime.state.plugins.configurations
        configuration = next(
            (item for item in configurations if str(item.name) == account.platform),
            None,
        )
        profiles = (
            IMPluginConfig.model_validate(configuration.config.values).profiles
            if configuration is not None
            else ()
        )
        profile = next(
            (item for item in profiles if item.name == account.profile_name), None
        )
        if profile is None:
            # Only a successful canonical owner read proving actual removal
            # releases custody. A disabled or replaced profile keeps its input.
            await self._release_removed(record)
            return False
        identity = profile.account_identity
        return (
            record.packet_resource_id is not None
            and profile.enabled
            and identity is not None
            and identity.principal == account.account_identity
            and identity.service == account.service_identity
            and any(
                source == record
                for source in self.runtime.state.gateways.im_discoveries
            )
        )

    async def consume(
        self,
        record: IMDiscoveryRecord,
        context_id: ContextId,
        command_id: CommandId,
        receipt: AppendReceipt,
    ) -> None:
        """Release the pending reference only after its exact Context receipt."""
        source_key = record.header.source_key
        consume_id = im_discovery_command_id(source_key, CONSUME_IM_DISCOVERY)
        await self._submit_terminal(
            Command(
                command_id=consume_id,
                name=CONSUME_IM_DISCOVERY,
                data=ConsumeIMDiscovery(
                    source_key=source_key,
                    context_id=context_id,
                    context_command_id=command_id,
                    context_receipt=receipt,
                    message_id=derive_message_id(consume_id, 0),
                    occurred_at=record.header.occurred_at,
                ),
            ),
            opposite=DISCARD_IM_DISCOVERY,
            record=record,
        )

    async def discard(
        self, record: IMDiscoveryRecord, account: MessagingAccountPermissionObject
    ) -> None:
        """Only an explicitly authorized exact account can release its input."""
        if account != record.header.account:
            raise PermissionError("IM discovery discard names another account")
        current = next(
            (
                source
                for source in self.runtime.state.gateways.im_discoveries
                if source.header.source_key == record.header.source_key
            ),
            None,
        )
        if current is not None and current.header != record.header:
            raise PermissionError(
                "IM discovery discard differs from its retained source"
            )
        authorize = self.authorize_discard
        if authorize is None:
            raise PermissionError("IM discovery discard requires account authorization")
        await authorize(
            (PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE),),
            reason="Discard the exact account's retained IM input",
        )
        await self._release_removed(record)

    async def _release_removed(self, record: IMDiscoveryRecord) -> None:
        """The caller proved explicit discard or actual canonical owner removal."""
        current = next(
            (
                source
                for source in self.runtime.state.gateways.im_discoveries
                if source.header.source_key == record.header.source_key
            ),
            None,
        )
        if current is not None and current.header != record.header:
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
        command_id = im_discovery_command_id(
            record.header.source_key, DISCARD_IM_DISCOVERY
        )
        await self._submit_terminal(
            Command(
                command_id=command_id,
                name=DISCARD_IM_DISCOVERY,
                data=DiscardIMDiscovery(
                    source_key=record.header.source_key,
                    owner=record.header.account.owner,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=record.header.occurred_at,
                ),
            ),
            opposite=CONSUME_IM_DISCOVERY,
            record=record,
        )

    async def _submit_terminal(
        self, command: Command, *, opposite: CommandName, record: IMDiscoveryRecord
    ) -> None:
        if not isinstance(command.data, (ConsumeIMDiscovery, DiscardIMDiscovery)):
            raise TypeError(
                "IM discovery terminal submission requires a terminal command"
            )
        try:
            await self.runtime.submit_instance(command)
        except IMDiscoveryRefused as refusal:
            if refusal.kind is not IMDiscoveryRefusalKind.SOURCE_ENDED:
                raise
            opposite_id = im_discovery_command_id(command.data.source_key, opposite)
            if await self.runtime.read_instance_command_receipt(
                opposite_id
            ) is None and not self._owner_removed(record):
                raise

    def _owner_removed(self, record: IMDiscoveryRecord) -> bool:
        account = record.header.account
        state = self.runtime.state
        if (
            account.owner.scope is OwnerScopeKind.CONTEXT
            and state.contexts.tombstone(ContextId(account.owner.owner_id)) is not None
        ):
            return True
        profile = state.gateways.profile(record.header.profile_id)
        return (
            profile is not None
            and profile.retired
            and profile.owner == account.owner
            and profile.platform == account.platform
            and profile.connection_name == account.profile_name
        )

    @staticmethod
    def _prepare(
        profile: GatewayProfile,
        event: IMEvent,
        envelope: NormalizedIngressEnvelope,
        account: MessagingAccountPermissionObject,
        source_key: IdempotencyKey,
        provider_key: str,
        occurred_at: OccurredAt,
    ) -> tuple[IMDiscoveryHeader, bytes]:
        frozen = envelope.model_copy(
            update={
                "attachments": (),
                "idempotency_key": source_key,
                "occurred_at": occurred_at,
            }
        )
        packet = IMDiscoverySourcePacket(
            envelope=frozen,
            attachments=tuple(
                IMDiscoveryAttachmentMetadata(
                    name=attachment.name, content_type=attachment.content_type
                )
                for attachment in envelope.attachments
            ),
        )
        packet_bytes = json.dumps(
            packet.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return IMDiscoveryHeader(
            source_key=source_key,
            account=account,
            profile_id=profile.profile_id,
            chat_id=event.chat_id,
            sender_id=event.sender_id,
            provider_key=provider_key,
            occurred_at=occurred_at,
            reserved_bytes=len(packet_bytes)
            + sum(len(attachment.content) for attachment in envelope.attachments),
            packet_digest=_digest(packet_bytes),
            attachment_digests=tuple(
                _digest(attachment.content) for attachment in envelope.attachments
            ),
        ), packet_bytes
