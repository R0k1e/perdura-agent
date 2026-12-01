"""Recoverable Instance intent -> Context store -> readiness acknowledgement."""

from __future__ import annotations

from typing import Protocol

from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.open_lineage import require_open_context
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.context_provisioning_definitions import PROVISION_CONTEXT
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId, ContextId, MessageId


class ContextProvisioningPort(Protocol):
    """Bound authenticated creation capabilities; each commit owns its receipt."""

    async def directory(self) -> ContextDirectory: ...

    async def record(self, context_id: ContextId) -> ContextRecord:
        """Read the current record of an existing Context."""
        ...

    async def authorize_provision(
        self, parent_context_id: ContextId | None
    ) -> None: ...

    async def commit_intent(
        self, intent: ContextProvisioningIntent
    ) -> ContextDirectoryEntry: ...

    async def ensure_context(self, entry: ContextDirectoryEntry) -> MessageId:
        """Create or recover the exact owned store and its ContextOpened fact."""
        ...

    async def acknowledge(
        self, entry: ContextDirectoryEntry, opened_message_id: MessageId
    ) -> ContextDirectoryEntry: ...


class ContextProvisioningService:
    """Serialize provisioning coordination without locking Step settlement."""

    def __init__(
        self, port: ContextProvisioningPort, *, coordinator: ContextAdmissionCoordinator
    ) -> None:
        self._port = port
        self._coordinator = coordinator

    async def create(self, intent: ContextProvisioningIntent) -> ContextDirectoryEntry:
        async with self._coordinator.hold():
            return await self.create_held(intent)

    async def create_held(
        self, intent: ContextProvisioningIntent
    ) -> ContextDirectoryEntry:
        self._coordinator.require_held()
        directory = await self._port.directory()
        deleted = next(
            (
                tombstone
                for tombstone in directory.deleted
                if tombstone.source_operation_identity
                == intent.source_operation_identity
            ),
            None,
        )
        if deleted is not None:
            raise ContextDeletedError(deleted.context_id)
        entry = next(
            (
                candidate
                for candidate in directory.entries
                if candidate.intent.source_operation_identity
                == intent.source_operation_identity
            ),
            None,
        )
        if (
            entry is None or entry.phase is ContextProvisioningPhase.INTENT
        ) and intent.parent_context_id is not None:
            require_open_context(await self._port.record(intent.parent_context_id))
        if entry is not None:
            if entry.intent != intent:
                raise ValueError("Provisioning operation identity has different inputs")
            if entry.phase is ContextProvisioningPhase.READY:
                return entry
        else:
            await self._port.authorize_provision(intent.parent_context_id)
            entry = await self._port.commit_intent(intent)
            if entry.intent != intent:
                raise ValueError("Provisioning committed another Context's intent")
            if entry.phase is ContextProvisioningPhase.READY:
                return entry
        opened = await self._port.ensure_context(entry)
        ready = await self._port.acknowledge(entry, opened)
        if ready.intent != intent:
            raise ValueError("Readiness acknowledgement changed the creation intent")
        if ready.provisioning_message_id != entry.provisioning_message_id:
            raise ValueError("Readiness acknowledgement names another creation fact")
        if ready.phase is not ContextProvisioningPhase.READY:
            raise ValueError("Context provisioning has not been acknowledged ready")
        if ready.opened_message_id != opened:
            raise ValueError("Readiness acknowledgement names another opened fact")
        return ready


def context_provisioning_command_id(intent: ContextProvisioningIntent) -> CommandId:
    return derive_ingress_command_id(
        IdempotencyKey(
            derive_intent_digest(
                "context.provision.source",
                intent.model_dump_json(
                    include={"source_context_id", "source_run_id", "operation_id"}
                ),
            )
        ),
        PROVISION_CONTEXT,
    )
