"""Reconcile opaque secret revisions against the owning canonical command receipt."""

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.app.secret_operations import SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.identities import CommandId, ContextId


class InstanceSecretReceiptPort(Protocol):
    @property
    def state(self) -> InstanceState: ...

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...


class ContextSecretReceiptPort(Protocol):
    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...


class SecretOperationRecovery:
    def __init__(
        self,
        backend: SecretOperationBackend,
        *,
        instance: InstanceSecretReceiptPort,
        contexts: ContextSecretReceiptPort,
    ) -> None:
        self._backend = backend
        self._instance = instance
        self._contexts = contexts
        self._startup_commands: frozenset[CommandId] | None = None

    async def recover_instance(self) -> None:
        pending = await to_thread.run_sync(self._backend.pending_receipts)
        if self._startup_commands is None:
            self._startup_commands = frozenset(
                receipt.command_id for receipt in pending
            )
        await self._reconcile(
            tuple(
                receipt.command_id
                for receipt in pending
                if receipt.binding.owner_kind is SecretBindingOwnerKind.INSTANCE
                and receipt.command_id in self._startup_commands
            ),
            self._instance.read_instance_command_receipt,
        )

    async def recover_context(self, context_id: ContextId) -> None:
        if self._startup_commands is None:
            raise ValueError("Secret recovery requires the Host startup inventory")
        if not any(
            entry.intent.context_id == context_id
            for entry in self._instance.state.contexts.entries
        ):
            raise ValueError(
                "Secret recovery requires the canonical Context directory entry"
            )
        pending = await to_thread.run_sync(self._backend.pending_receipts)
        await self._reconcile(
            tuple(
                receipt.command_id
                for receipt in pending
                if receipt.binding.owner_kind is SecretBindingOwnerKind.CONTEXT
                and receipt.binding.owner_id == context_id
                and receipt.command_id in self._startup_commands
            ),
            partial(self._contexts.read_command_receipt, context_id),
        )

    async def _reconcile(
        self,
        command_ids: tuple[CommandId, ...],
        read_receipt: Callable[[CommandId], Awaitable[CommandCommitReceipt | None]],
    ) -> None:
        committed: set[CommandId] = set()
        uncommitted: set[CommandId] = set()
        for command_id in command_ids:
            receipt = await read_receipt(command_id)
            if receipt is None:
                uncommitted.add(command_id)
            else:
                committed.add(command_id)
        await to_thread.run_sync(
            partial(
                self._backend.recover,
                committed=frozenset(committed),
                uncommitted=frozenset(uncommitted),
            )
        )
