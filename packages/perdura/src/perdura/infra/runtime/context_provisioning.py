"""Provisioning saga adapter over the real Instance and native Context writers."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from perdura.app.context_actor_access import (
    ContextNotFoundError,
)
from perdura.app.context_provisioning import context_provisioning_command_id
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    ACKNOWLEDGE_CONTEXT,
    PROVISION_CONTEXT,
    AcknowledgeContext,
    ProvisionContext,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId, MessageId, OccurredAt


class InstanceContextControl(Protocol):
    @property
    def state(self) -> InstanceState: ...
    @property
    def control_plane_fault(self) -> BaseException | None: ...
    async def submit_instance(self, command: Command) -> AppendReceipt: ...


class LocalContextProvisioning:
    def __init__(
        self,
        *,
        instance: InstanceContextControl,
        contexts: ContextSupervisor,
        authorize: Callable[[ContextId | None], Awaitable[None]],
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._instance = instance
        self._contexts = contexts
        self._authorize = authorize
        self._clock = clock

    async def directory(self) -> ContextDirectory:
        fault = self._instance.control_plane_fault
        if fault is not None:
            raise ActorFaultedError(
                "Instance Context directory is unavailable"
            ) from fault
        return self._instance.state.contexts

    async def record(self, context_id: ContextId) -> ContextRecord:
        return (await self._contexts.snapshot(context_id)).record

    async def authorize_provision(self, parent_context_id: ContextId | None) -> None:
        await self._authorize(parent_context_id)

    async def commit_intent(
        self, intent: ContextProvisioningIntent
    ) -> ContextDirectoryEntry:
        command_id = context_provisioning_command_id(intent)
        message_id = derive_message_id(command_id, 0)
        receipt = await self._instance.submit_instance(
            Command(
                command_id=command_id,
                name=PROVISION_CONTEXT,
                data=ProvisionContext(
                    intent=intent, message_id=message_id, occurred_at=self._clock()
                ),
            )
        )
        stored_id = stored_message_id(command_id, receipt.message_ids)
        if len(receipt.message_ids) != 1 or stored_id is None:
            raise ValueError("Instance provisioning returned another Command's receipt")
        entry = await self._entry(intent.context_id)
        if entry.provisioning_message_id != stored_id:
            raise ValueError(
                "Instance directory contains another provisioning identity"
            )
        return entry

    async def ensure_context(self, entry: ContextDirectoryEntry) -> MessageId:
        await self._authorize(entry.intent.parent_context_id)
        return await self._contexts.ensure_context(entry)

    async def acknowledge(
        self, entry: ContextDirectoryEntry, opened_message_id: MessageId
    ) -> ContextDirectoryEntry:
        await self._authorize(entry.intent.parent_context_id)
        command_id = derive_downstream_command_id(
            entry.provisioning_message_id, ACKNOWLEDGE_CONTEXT
        )
        message_id = derive_message_id(command_id, 0)
        receipt = await self._instance.submit_instance(
            Command(
                command_id=command_id,
                name=ACKNOWLEDGE_CONTEXT,
                data=AcknowledgeContext(
                    context_id=entry.intent.context_id,
                    provisioning_message_id=entry.provisioning_message_id,
                    opened_message_id=opened_message_id,
                    message_id=message_id,
                    occurred_at=self._clock(),
                ),
            )
        )
        if len(receipt.message_ids) != 1 or (
            stored_message_id(command_id, receipt.message_ids) is None
        ):
            raise ValueError("Instance readiness returned another Command's receipt")
        return await self._entry(entry.intent.context_id)

    async def _entry(self, context_id: ContextId) -> ContextDirectoryEntry:
        directory = await self.directory()
        entry = next(
            (
                item
                for item in directory.entries
                if item.intent.context_id == context_id
            ),
            None,
        )
        if entry is None:
            raise ContextNotFoundError(context_id)
        return entry
