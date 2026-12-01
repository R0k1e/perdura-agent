"""Frozen same-scope Resource identity and metadata contracts."""

from __future__ import annotations

from bisect import bisect_left
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, NewType, Self

from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.primitive.identities import ExportId, MessageId, ResourceId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

ByteCount = NewType("ByteCount", Annotated[int, Field(ge=0)])
ResourceStoreLocator = NewType(
    "ResourceStoreLocator",
    Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)],
)


class ResourceScope(StrEnum):
    """Closed scope values without importing Actor or MessageDefinition layers."""

    INSTANCE = "instance"
    CONTEXT = "context"


class ResourceRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    resource_id: ResourceId
    digest: ResourceDigest
    size: ByteCount
    media_type: MediaType
    locator: ResourceStoreLocator

    @model_validator(mode="after")
    def _validate_locator(self) -> Self:
        validate_resource_locator(self.locator)
        expected = canonical_resource_locator(self.digest)
        if self.locator != expected:
            raise ValueError(
                "ResourceRecord.locator must be canonical for digest; "
                f"expected={expected!r} actual={self.locator!r}"
            )
        return self


class ResourceExportHead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    export_id: ExportId
    version: MessageId
    label: str = Field(min_length=1)


class ResourceState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: ResourceScope
    records: tuple[ResourceRecord, ...] = ()
    export_heads: tuple[ResourceExportHead, ...] = ()

    @field_validator("records")
    @classmethod
    def _require_unique_ids(
        cls,
        value: tuple[ResourceRecord, ...],
    ) -> tuple[ResourceRecord, ...]:
        ids = tuple(record.resource_id for record in value)
        if len(ids) != len(frozenset(ids)):
            raise ValueError("ResourceState requires unique ResourceIds")
        return tuple(sorted(value, key=lambda record: str(record.resource_id)))

    @model_validator(mode="after")
    def _valid_exports(self) -> Self:
        if self.export_heads and self.scope is not ResourceScope.CONTEXT:
            raise ValueError("Explicit resource exports belong to a Context")
        identities = tuple(item.export_id for item in self.export_heads)
        if len(identities) != len(set(identities)):
            raise ValueError("Each export selector has exactly one current head")
        return self

    def get(self, resource_id: ResourceId) -> ResourceRecord | None:
        position = bisect_left(
            self.records, resource_id, key=lambda record: record.resource_id
        )
        if (
            position < len(self.records)
            and self.records[position].resource_id == resource_id
        ):
            return self.records[position]
        return None

    def require(self, resource_id: ResourceId) -> ResourceRecord:
        record = self.get(resource_id)
        if record is None:
            raise ResourceNotRegistered(
                resource_id=resource_id,
                scope=self.scope.value,
            )
        return record


def canonical_resource_locator(digest: ResourceDigest) -> ResourceStoreLocator:
    return ResourceStoreLocator(f"sha256/{str(digest)[:2]}/{digest}")


def validate_resource_locator(locator: ResourceStoreLocator) -> None:
    raw = str(locator)
    if "\\" in raw or ":" in raw:
        raise ValueError(
            f"ResourceStoreLocator must be a confined POSIX relative path; locator={raw!r}"
        )
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(
            f"ResourceStoreLocator must be a confined relative path; locator={raw!r}"
        )


__all__ = [
    "ByteCount",
    "ResourceExportHead",
    "ResourceRecord",
    "ResourceScope",
    "ResourceState",
    "ResourceStoreLocator",
    "canonical_resource_locator",
    "validate_resource_locator",
]
