"""Perdura's own authority in the one delivery entry.

It serves a message from outside, and the sends and delegations of CodeRuns,
whose operation the conversation dispatcher has already checked.

An inbound IM message reaches the Context its conversation is bound to. When
that Context is in a workspace Perdura reclaimed, the message restores the
workspace through `deliver_to_workspace`, exactly as the person's own message
does; a workspace the person archived stays closed and refuses it.
"""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.workspace_restore import WorkspaceRestorePorts
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.primitive.identities import CommandId, ContextId, OccurredAt


class InboundWorkspaceContexts(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


class InboundWorkspaceCommands(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


@dataclass(frozen=True)
class InboundWorkspaces:
    """The runtime's authority to restore and write the workspace a message reaches.

    It is both the entry's sender and its restore ports: an inbound message has
    no caller of its own, and its conversation binding already chose the
    Context it reaches. A CodeRun's send or delegation reaches only an Agent
    directly below its own, which its caller checks before the entry restores.
    """

    coordinator: ContextAdmissionCoordinator
    contexts: InboundWorkspaceContexts
    commands: InboundWorkspaceCommands
    lineage_for_held: Callable[[ContextState], Awaitable[ContextLineage]]
    directory: Callable[[], ContextDirectory]
    clock: Callable[[], OccurredAt]
    deadline: Callable[[], LocalDeadline]

    def hold(self) -> AbstractAsyncContextManager[None]:
        return self.coordinator.hold()

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        return await self.commands.submit_held(context_id, command, deadline=deadline)

    async def directory_held(self) -> ContextDirectory:
        self.coordinator.require_held()
        return self.directory()

    def may_restore(self, directory: ContextDirectory, workspace_id: ContextId) -> bool:
        del directory, workspace_id
        return True

    def restore_ports(self, workspace_id: ContextId) -> WorkspaceRestorePorts:
        del workspace_id
        return self

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self.contexts.subscribe(context_id)

    def command_time(self) -> OccurredAt:
        return self.clock()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.contexts.snapshot(context_id)

    async def receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self.contexts.read_command_receipt(context_id, command_id)

    async def lineage(self, state: ContextState) -> ContextLineage:
        return await self.lineage_for_held(state)

    async def submit(self, context_id: ContextId, command: Command) -> None:
        await self.commands.submit_held(context_id, command, deadline=self.deadline())


__all__ = [
    "InboundWorkspaceCommands",
    "InboundWorkspaceContexts",
    "InboundWorkspaces",
]
