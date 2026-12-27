"""Several stored Contexts for a use case that asks each of them."""

from collections.abc import Callable
from pathlib import Path
from typing import cast

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.resting_contexts import ContextRest, RestingContexts
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ContextTransaction, context_of
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
)
from pydantic import BaseModel

from helpers.context_execution import responsible_descriptor
from helpers.context_store import ContextStore, open_context_store
from helpers.instance_rows import instance_rows

PERSONAL = ContextId("personal")


def directory_entry(
    context_id: ContextId,
    parent: ContextId | None,
    layer: AgentRole = AgentRole.WORKSPACE,
) -> ContextDirectoryEntry:
    return ContextDirectoryEntry(
        intent=ContextProvisioningIntent(
            context_id=context_id,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else layer,
            operation_id=OperationId(f"provision-{context_id}"),
            title=context_id,
            instructions="",
            initial_responsible=responsible_descriptor(context_id),
            parent_endpoint=None if parent is None else responsible_descriptor(parent),
            initial_declarations=ContextDeclarations(),
        ),
        provisioning_message_id=MessageId(f"provisioned-{context_id}"),
        phase=ContextProvisioningPhase.READY,
        opened_message_id=MessageId(f"open-{context_id}"),
    )


def instance_of(*entries: ContextDirectoryEntry) -> InstanceRows:
    return instance_rows(
        contexts=ContextDirectory(personal_context_id=PERSONAL, entries=entries)
    )


class ContextStores:
    """Each Context's real store. One without a store cannot be read."""

    def __init__(self) -> None:
        self.stores: dict[ContextId, ContextStore] = {}

    async def open(
        self,
        path: Path,
        context_id: ContextId,
        *rows: BaseModel,
        layer: AgentRole = AgentRole.WORKSPACE,
    ) -> None:
        store = await open_context_store(
            path / f"{context_id}.sqlite", *rows, context_id=context_id
        )

        def named(tx: ContextTransaction) -> None:
            row = context_of(tx)
            tx.delete(row)
            tx.put(row.model_copy(update={"context_id": context_id, "layer": layer}))

        await store.step(named)
        self.stores[context_id] = store

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        if context_id not in self.stores:
            raise ContextRuntimeUnavailableError(context_id)
        return await self.stores[context_id].read(question)

    async def close(self) -> None:
        for store in self.stores.values():
            await store.log.close()


class RestJudge:
    """The rest rule on several stores; it records the closes it requests."""

    def __init__(self, contexts: ContextStores, instance: InstanceRows) -> None:
        self.closed: list[Command] = []
        self.owned: tuple[PluginName, ...] = ()
        self._rule = RestingContexts(
            contexts=contexts,
            instance=lambda: instance,
            wakes=lambda _rows, _entry: False,
            execution=ExecutionConfig(
                runtime_operation_timeout_seconds=10,
                maintenance_idle_min_tail_chars=100,
            ),
            applications=self,
            commands=self,
            coordinator=ContextAdmissionCoordinator(),
            deadline=lambda: cast(LocalDeadline, None),
            clock=lambda: OccurredAt(9.0),
        )

    async def __call__(self, context_id: ContextId) -> ContextRest:
        return await self._rule(context_id)

    async def owned_held(self, state: ContextNow) -> tuple[PluginName, ...]:
        assert state.record.context_id
        return self.owned

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        assert context_id
        self.closed.append(command)
        return cast(AppendReceipt, None)
