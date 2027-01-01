"""Bind the sole Resource service to an actual native Context writer and CAS."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.resource import MediaType
from perdura.app.resource_use_cases import ResourceApplicationService, prepare_resource
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.rows import RESOURCE
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.models import ResourceRecord, ResourceScope
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, ResourceId


@dataclass(frozen=True)
class ContextResourceCommandAccess:
    """Internal byte capability; its caller admits the mutation under the coordinator."""

    contexts: ContextSupervisor
    context_id: ContextId
    deadline: Callable[[], LocalDeadline]

    async def find(self, resource_id: ResourceId) -> ResourceRecord | None:
        return await self.contexts.read(
            self.context_id, lambda rows: rows.get(RESOURCE, str(resource_id))
        )

    async def writable(self) -> bool:
        record = (await self.contexts.now(self.context_id)).record
        return (
            record.opened_message_id is not None
            and record.lifecycle is ContextLifecycle.OPEN
        )

    async def submit(self, command: Command) -> AppendReceipt:
        return await self.contexts.submit(
            self.context_id, command, deadline=self.deadline()
        )


@dataclass(frozen=True)
class ContextResourceServices:
    instance_root: Path
    contexts: ContextSupervisor
    deadline: Callable[[], LocalDeadline]

    def prepare(
        self,
        context_id: ContextId,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
    ) -> ResourceRecord:
        self.contexts.require_storage_available()
        return prepare_resource(
            ContentAddressedResourceStore(
                context_resources_root(self.instance_root, context_id)
            ),
            idempotency_key=idempotency_key,
            data=data,
            media_type=media_type,
        )

    def __call__(self, context_id: ContextId) -> ResourceApplicationService:
        return ResourceApplicationService(
            scope=ResourceScope.CONTEXT,
            store=ContentAddressedResourceStore(
                context_resources_root(self.instance_root, context_id)
            ),
            access=ContextResourceCommandAccess(
                self.contexts, context_id, self.deadline
            ),
        )
