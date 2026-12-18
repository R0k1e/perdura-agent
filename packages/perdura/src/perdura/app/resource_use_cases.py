"""Single owner-scoped application boundary for immutable Resource bytes."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
    derive_resource_id,
    resource_id_forms,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.commands import (
    RegisterResource,
    register_resource_command_name,
)
from perdura.kernel.resource.errors import ResourceAccessDenied
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    ResourceStoreLocator,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OccurredAt, ResourceId


class ResourceCommandAccess(Protocol):
    def snapshot(self) -> ResourceState: ...

    def writable(self) -> bool: ...

    async def submit(self, command: Command) -> AppendReceipt: ...


class ResourceContentWrite(Protocol):
    @property
    def digest(self) -> ResourceDigest: ...

    @property
    def size(self) -> ByteCount: ...

    @property
    def locator(self) -> ResourceStoreLocator: ...


class ResourceContentStore(Protocol):
    def put(self, data: bytes) -> ResourceContentWrite: ...

    def read(self, record: ResourceRecord) -> bytes: ...

    def verify(self, record: ResourceRecord) -> bool: ...

    def resolve_content_path(self, locator: ResourceStoreLocator) -> Path: ...


def prepare_resource(
    store: ResourceContentStore,
    *,
    idempotency_key: IdempotencyKey,
    data: bytes,
    media_type: MediaType,
) -> ResourceRecord:
    """Prepare immutable bytes before an owning writer publishes their reference."""
    written = store.put(data)
    return ResourceRecord(
        resource_id=derive_resource_id(idempotency_key),
        digest=written.digest,
        size=written.size,
        media_type=media_type,
        locator=written.locator,
    )


class ResourceApplicationService:
    """Put bytes, commit their metadata, then resolve only through reducer state."""

    def __init__(
        self,
        *,
        scope: ResourceScope,
        store: ResourceContentStore,
        access: ResourceCommandAccess,
    ) -> None:
        current = access.snapshot()
        if current.scope is not scope:
            raise ValueError(
                "ResourceApplicationService scope does not match its state access; "
                f"service_scope={scope.value!r} state_scope={current.scope.value!r}"
            )
        self._scope = scope
        self._store = store
        self._access = access

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        if not self._access.writable():
            raise ResourceAccessDenied(
                scope=self._scope.value,
                reason="the owning scope is archived or otherwise read-only",
            )
        record = self.prepare(
            idempotency_key=idempotency_key,
            data=data,
            media_type=media_type,
        )
        command_name = register_resource_command_name(self._scope)
        command_id = derive_ingress_command_id(idempotency_key, command_name)
        message_id = derive_message_id(command_id, 0)
        command_data = RegisterResource(
            record=record, message_id=message_id, occurred_at=occurred_at
        )
        receipt = await self._access.submit(
            Command(
                command_id=command_id,
                name=command_name,
                data=command_data,
            )
        )
        if len(receipt.message_ids) != 1 or (
            stored_message_id(command_id, receipt.message_ids) is None
        ):
            raise ValueError(
                "ResourceApplicationService.register received an invalid Actor receipt; "
                f"resource_id={record.resource_id!r} expected={(message_id,)!r} "
                f"actual={receipt.message_ids!r}"
            )
        committed = self._access.snapshot().require(record.resource_id)
        if committed != record:
            raise ValueError(
                "ResourceApplicationService.register committed metadata differs from "
                f"the verified bytes; resource_id={record.resource_id!r}"
            )
        self._store.verify(committed)
        return record.resource_id

    def prepare(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
    ) -> ResourceRecord:
        """Write immutable bytes without creating an owner-visible reference."""
        current = self._access.snapshot()
        prepared = prepare_resource(
            self._store,
            idempotency_key=idempotency_key,
            data=data,
            media_type=media_type,
        )
        # A Resource registered before the short form keeps its stored identity
        # when the same key is retried.
        legacy_id = resource_id_forms(idempotency_key)[1]
        if current.get(legacy_id) is not None:
            return prepared.model_copy(update={"resource_id": legacy_id})
        return prepared

    def read(self, resource_id: ResourceId) -> bytes:
        record = self._access.snapshot().require(resource_id)
        return self._store.read(record)

    def resolve_record(self, resource_id: ResourceId) -> ResourceRecord:
        record = self._access.snapshot().require(resource_id)
        self._store.verify(record)
        return record

    def materialize_path(self, resource_id: ResourceId) -> str:
        """Return the confined immutable store path for provider materialization."""

        record = self.resolve_record(resource_id)
        resolver = getattr(self._store, "resolve_content_path", None)
        if resolver is None:
            raise ResourceAccessDenied(
                scope=self._scope.value,
                reason="the content store cannot expose a provider materialization path",
            )
        path = resolver(record.locator)
        return str(path)


__all__ = [
    "ResourceApplicationService",
    "ResourceCommandAccess",
    "ResourceContentStore",
    "ResourceContentWrite",
]
