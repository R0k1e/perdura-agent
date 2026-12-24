"""Canonical reservation, publication and release of unbound IM input."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from perdura.abi.context import ContextRevision
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.im_discovery_models import (
    IM_DISCOVERY_BYTE_LIMIT,
    IM_DISCOVERY_INSTANCE_LIMIT,
    IM_DISCOVERY_PROFILE_LIMIT,
    IMDiscoveryHeader,
    IMDiscoveryRecord,
    IMDiscoveryRefusalKind,
    IMDiscoveryRefused,
)
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
)
from pydantic import BaseModel, ConfigDict

RESERVE_IM_DISCOVERY = CommandName("gateway.reserve_im_discovery")
RETAIN_IM_DISCOVERY = CommandName("gateway.retain_im_discovery")
CONSUME_IM_DISCOVERY = CommandName("gateway.consume_im_discovery")
DISCARD_IM_DISCOVERY = CommandName("gateway.discard_im_discovery")

IM_DISCOVERY_RESERVED = parse_message_name("gateway.im_discovery_reserved")
IM_DISCOVERY_RETAINED = parse_message_name("gateway.im_discovery_retained")
IM_DISCOVERY_CONSUMED = parse_message_name("gateway.im_discovery_consumed")
IM_DISCOVERY_DISCARDED = parse_message_name("gateway.im_discovery_discarded")


class _DiscoveryCommand(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    message_id: MessageId
    occurred_at: OccurredAt


class ReserveIMDiscovery(_DiscoveryCommand):
    header: IMDiscoveryHeader
    context_profile_revision: ContextRevision | None = None


class RetainIMDiscovery(_DiscoveryCommand):
    source_key: IdempotencyKey
    packet_resource_id: ResourceId
    attachment_resource_ids: tuple[ResourceId, ...] = ()


class ConsumeIMDiscovery(_DiscoveryCommand):
    source_key: IdempotencyKey
    context_id: ContextId
    context_command_id: CommandId
    context_receipt: AppendReceipt


class DiscardIMDiscovery(_DiscoveryCommand):
    source_key: IdempotencyKey
    owner: IMProfileOwner


class IMDiscoveryReserved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    header: IMDiscoveryHeader
    context_profile_revision: ContextRevision | None = None


class IMDiscoveryRetained(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source_key: IdempotencyKey
    packet_resource_id: ResourceId
    attachment_resource_ids: tuple[ResourceId, ...] = ()


class IMDiscoveryConsumed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source_key: IdempotencyKey
    context_id: ContextId
    context_command_id: CommandId
    context_receipt: AppendReceipt


class IMDiscoveryDiscarded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source_key: IdempotencyKey
    owner: IMProfileOwner


def require_im_discovery(
    state: InstanceGatewayState, source_key: IdempotencyKey
) -> IMDiscoveryRecord:
    record = next(
        (row for row in state.im_discoveries if row.header.source_key == source_key),
        None,
    )
    if record is None:
        raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_ENDED)
    return record


def reserve_im_discovery(tx: InstanceTransaction, data: ReserveIMDiscovery) -> None:
    header = data.header
    gateways = tx.rows.gateways
    if header.account.owner.scope is OwnerScopeKind.CONTEXT:
        origin = data.context_profile_revision
        owner_id = ContextId(header.account.owner.owner_id)
        entry = tx.rows.contexts.entry(owner_id)
        # Receiving admission checks the actual Context config and open
        # lifecycle. The Instance owns its directory and this revision ref,
        # rather than a second copy of the profile configuration.
        if (
            origin is None
            or origin.context_id != owner_id
            or entry is None
            or entry.phase is not ContextProvisioningPhase.READY
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.PROFILE_UNAVAILABLE)
    else:
        profile = gateways.profile(header.profile_id)
        if (
            data.context_profile_revision is not None
            or profile is None
            or profile.retired
            or profile.owner != header.account.owner
            or profile.platform != header.account.platform
            or profile.connection_name != header.account.profile_name
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.PROFILE_UNAVAILABLE)
    reserved = IMDiscoveryRecord(
        header=header, context_profile_revision=data.context_profile_revision
    )
    records = gateways.im_discoveries
    existing = next(
        (record for record in records if record.header.source_key == header.source_key),
        None,
    )
    if existing is not None:
        if (
            existing.header != header
            or existing.context_profile_revision != data.context_profile_revision
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
    else:
        if any(record.header.same_slot(header) for record in records):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SLOT_OCCUPIED)
        if (
            sum(record.header.profile_id == header.profile_id for record in records)
            >= IM_DISCOVERY_PROFILE_LIMIT
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.PROFILE_CAPACITY)
        if len(records) >= IM_DISCOVERY_INSTANCE_LIMIT:
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.INSTANCE_CAPACITY)
        if (
            sum(record.header.reserved_bytes for record in records)
            + header.reserved_bytes
            > IM_DISCOVERY_BYTE_LIMIT
        ):
            raise IMDiscoveryRefused(IMDiscoveryRefusalKind.BYTE_CAPACITY)
        tx.put(reserved)
    tx.fact(
        IM_DISCOVERY_RESERVED,
        IMDiscoveryReserved(
            header=header, context_profile_revision=data.context_profile_revision
        ),
        authority=MessageAuthority.EXTERNAL,
    )


def retain_im_discovery(tx: InstanceTransaction, data: RetainIMDiscovery) -> None:
    record = require_im_discovery(tx.rows.gateways, data.source_key)
    if record.packet_resource_id is not None and (
        record.packet_resource_id != data.packet_resource_id
        or record.attachment_resource_ids != data.attachment_resource_ids
    ):
        raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
    resources = tuple(
        tx.rows.resources.require(resource_id)
        for resource_id in (data.packet_resource_id, *data.attachment_resource_ids)
    )
    if tuple(resource.digest for resource in resources) != (
        record.header.packet_digest,
        *record.header.attachment_digests,
    ):
        raise IMDiscoveryRefused(IMDiscoveryRefusalKind.SOURCE_CHANGED)
    if sum(resource.size for resource in resources) != record.header.reserved_bytes:
        raise ValueError("IM discovery resource sizes differ from the byte reservation")
    tx.put(
        IMDiscoveryRecord(
            header=record.header,
            context_profile_revision=record.context_profile_revision,
            packet_resource_id=data.packet_resource_id,
            attachment_resource_ids=data.attachment_resource_ids,
        )
    )
    tx.fact(
        IM_DISCOVERY_RETAINED,
        IMDiscoveryRetained(
            source_key=data.source_key,
            packet_resource_id=data.packet_resource_id,
            attachment_resource_ids=data.attachment_resource_ids,
        ),
    )


def consume_im_discovery(tx: InstanceTransaction, data: ConsumeIMDiscovery) -> None:
    record = require_im_discovery(tx.rows.gateways, data.source_key)
    if record.packet_resource_id is None:
        raise ValueError("IM discovery must be retained before it can be consumed")
    expected_command = derive_ingress_command_id(data.source_key, POST_MESSAGE)
    if (
        data.context_command_id != expected_command
        or derive_message_id(expected_command, 0)
        not in data.context_receipt.message_ids
    ):
        raise ValueError(
            "IM discovery consumption requires its exact Context ingress receipt"
        )
    tx.delete(record)
    tx.fact(
        IM_DISCOVERY_CONSUMED,
        IMDiscoveryConsumed(
            source_key=data.source_key,
            context_id=data.context_id,
            context_command_id=data.context_command_id,
            context_receipt=data.context_receipt,
        ),
    )


def discard_im_discovery(tx: InstanceTransaction, data: DiscardIMDiscovery) -> None:
    record = require_im_discovery(tx.rows.gateways, data.source_key)
    if record.header.account.owner != data.owner:
        raise PermissionError(
            "Only the actual account owner can discard its IM discovery"
        )
    tx.delete(record)
    tx.fact(
        IM_DISCOVERY_DISCARDED,
        IMDiscoveryDiscarded(source_key=data.source_key, owner=data.owner),
    )
