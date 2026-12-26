"""Bounded Instance-owned references for IM messages that wait to be delivered.

A conversation without a destination keeps its first message only. A bound one
keeps those that wait for the end of a send there, in the order they came.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.gateway import GatewayProfileId, gateway_profile_id
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OccurredAt, ResourceId
from pydantic import BaseModel, ConfigDict, Field, model_validator

IM_DISCOVERY_PROFILE_LIMIT = 64
IM_DISCOVERY_INSTANCE_LIMIT = 256
IM_DISCOVERY_BYTE_LIMIT = 64 * 1024 * 1024


class IMDiscoveryRefusalKind(StrEnum):
    SLOT_OCCUPIED = "slot_occupied"
    PROFILE_CAPACITY = "profile_capacity"
    INSTANCE_CAPACITY = "instance_capacity"
    BYTE_CAPACITY = "byte_capacity"
    SOURCE_CHANGED = "source_changed"
    SOURCE_ENDED = "source_ended"
    PROFILE_UNAVAILABLE = "profile_unavailable"


class IMDiscoveryRefused(CommandRefusal, ValueError):
    """Preservation refused without replacing or evicting accepted input."""

    def __init__(self, kind: IMDiscoveryRefusalKind) -> None:
        self.kind = kind
        super().__init__(f"IM discovery preservation refused: {kind.value}")


def im_discovery_source_key(
    *,
    account: MessagingAccountPermissionObject,
    profile_id: GatewayProfileId,
    chat_id: str,
    sender_id: str,
    provider_key: str,
) -> IdempotencyKey:
    """One source identity, including account/service and the actual author."""
    return IdempotencyKey(
        "im-discovery:"
        + derive_intent_digest(
            "im-discovery-source",
            account.model_dump_json(),
            str(profile_id),
            chat_id,
            sender_id,
            provider_key,
        )
    )


class IMDiscoveryHeader(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_key: IdempotencyKey
    account: MessagingAccountPermissionObject
    profile_id: GatewayProfileId
    chat_id: str = Field(min_length=1)
    sender_id: str = Field(min_length=1)
    provider_key: str = Field(min_length=1)
    occurred_at: OccurredAt
    reserved_bytes: int = Field(strict=True, gt=0)
    packet_digest: ResourceDigest
    attachment_digests: tuple[ResourceDigest, ...] = ()
    behind_a_send: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _validate_source_identity(self) -> Self:
        if self.profile_id != gateway_profile_id(
            self.account.owner, self.account.platform, self.account.profile_name
        ):
            raise ValueError("IM discovery profile differs from its account namespace")
        expected = im_discovery_source_key(
            account=self.account,
            profile_id=self.profile_id,
            chat_id=self.chat_id,
            sender_id=self.sender_id,
            provider_key=self.provider_key,
        )
        if self.source_key != expected:
            raise ValueError("IM discovery source key differs from its frozen identity")
        return self

    def same_slot(self, other: IMDiscoveryHeader) -> bool:
        return (
            not (self.behind_a_send or other.behind_a_send)
            and self.account == other.account
            and self.profile_id == other.profile_id
            and self.chat_id == other.chat_id
        )


class IMDiscoveryRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    header: IMDiscoveryHeader
    packet_resource_id: ResourceId | None = None
    attachment_resource_ids: tuple[ResourceId, ...] = ()
    context_profile_revision: ContextRevision | None = None

    @model_validator(mode="after")
    def _validate_attachment_references(self) -> Self:
        if self.header.account.owner.scope is OwnerScopeKind.CONTEXT:
            if (
                self.context_profile_revision is None
                or str(self.context_profile_revision.context_id)
                != self.header.account.owner.owner_id
            ):
                raise ValueError(
                    "Context IM discovery requires its canonical owner revision"
                )
        elif self.context_profile_revision is not None:
            raise ValueError("Instance IM discovery cannot claim a Context revision")
        if self.packet_resource_id is None:
            if self.attachment_resource_ids:
                raise ValueError("Reserved IM discovery cannot publish attachment refs")
        elif len(self.attachment_resource_ids) != len(self.header.attachment_digests):
            raise ValueError(
                "Retained IM discovery requires every attachment reference"
            )
        return self


def validate_im_discovery_records(records: tuple[IMDiscoveryRecord, ...]) -> None:
    """Validate recovered metadata without reading message bodies or resources."""
    for index, record in enumerate(records):
        if any(record.header.same_slot(other.header) for other in records[:index]):
            raise ValueError("IM discovery has more than one pending source in a slot")
    if len({record.header.source_key for record in records}) != len(records):
        raise ValueError("IM discovery source identities must be unique")
    if len(records) > IM_DISCOVERY_INSTANCE_LIMIT:
        raise ValueError("IM discovery exceeds the Instance pending limit")
    if any(
        sum(other.header.profile_id == record.header.profile_id for other in records)
        > IM_DISCOVERY_PROFILE_LIMIT
        for record in records
    ):
        raise ValueError("IM discovery exceeds a profile pending limit")
    if (
        sum(record.header.reserved_bytes for record in records)
        > IM_DISCOVERY_BYTE_LIMIT
    ):
        raise ValueError("IM discovery exceeds the Instance byte reservation")
