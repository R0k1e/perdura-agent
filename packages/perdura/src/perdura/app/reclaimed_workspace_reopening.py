"""The one delivery entry for an actionable message to a workspace or child Agent.

A message from the person, from an Agent above or from an IM conversation bound
to the workspace reaches it through `deliver_to_workspace`: a reclaim still closing the workspace is waited for, a
workspace Perdura reclaimed is restored with the Contexts its reclaim closed,
and then the message is delivered under the admission hold. Senders differ
only in the authority their `ReclaimedWorkspaceSender` reads and writes with.
A workspace the person archived stays closed and its delivery is refused.
"""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

import anyio
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import MutationCallContext
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.workspace_restore import WorkspaceRestore, WorkspaceRestorePorts
from perdura.kernel.context.lifecycle_commands import close_open_revision
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    RuntimeComponentId,
)

WORKSPACE_RECLAIM_COMPONENT = RuntimeComponentId("workspace.reclaim")

# How long a message waits for a reclaim already under way to finish closing,
# so that it can reopen the workspace instead of meeting it half closed.
RECLAIM_SETTLE_WAIT_SECONDS = 30.0


def reclaim_close_command_id(workspace_id: ContextId, open_revision: int) -> CommandId:
    """Identity of the close a reclaim submits for one open workspace revision."""

    return CommandId(
        derive_intent_digest("workspace.reclaim", str(workspace_id), str(open_revision))
    )


def reclaimed_reopen_command_id(
    workspace_id: ContextId, closed_revision: int
) -> CommandId:
    """Identity of the restore a message makes of one reclaimed workspace."""

    return CommandId(
        derive_intent_digest(
            "workspace.reclaim.reopen", str(workspace_id), str(closed_revision)
        )
    )


async def was_reclaimed(
    state: ContextState,
    receipt: Callable[[ContextId, CommandId], Awaitable[CommandCommitReceipt | None]],
) -> bool:
    """Whether this close cascade is still owned by automatic reclaim."""

    open_revision = close_open_revision(state.record)
    if open_revision is None or state.reclaimed_close_archived:
        return False
    command_id = reclaim_close_command_id(state.record.context_id, open_revision)
    return await receipt(state.record.context_id, command_id) is not None


def recorded_lineage(
    directory: ContextDirectory, context_id: ContextId
) -> tuple[ContextId, ...]:
    """A Context and its ancestors up to its workspace, the workspace first."""

    lineage: list[ContextId] = []
    current: ContextId | None = context_id
    while current is not None:
        entry = directory.entry(current)
        if entry is None or entry.intent.layer is AgentRole.PERSONAL:
            return ()
        lineage.append(current)
        if entry.intent.layer is AgentRole.WORKSPACE:
            return tuple(reversed(lineage))
        current = entry.intent.parent_context_id
    return ()


class ReclaimedWorkspaceSender(Protocol):
    """The authority one sender reads, waits and restores a workspace with."""

    async def directory_held(self) -> ContextDirectory: ...

    def may_restore(self, directory: ContextDirectory, workspace_id: ContextId) -> bool:
        """Whether this sender's message may reopen that workspace."""
        ...

    def restore_ports(self, workspace_id: ContextId) -> WorkspaceRestorePorts: ...

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...

    def command_time(self) -> OccurredAt: ...


async def deliver_to_workspace[A, T](
    hold: Callable[[], AbstractAsyncContextManager[None]],
    sender: ReclaimedWorkspaceSender | None,
    admit: Callable[[], Awaitable[tuple[A, ContextId | None]]],
    deliver: Callable[[A, ContextState | None], Awaitable[T]],
) -> T:
    """Admit, wait out a reclaim, restore a reclaimed workspace, then deliver.

    ``admit`` runs under the hold and names the Context the message reaches,
    or None when it reaches none; ``deliver`` then runs under the same hold
    with the reached Context's state after a restore, or None. Waiting for a
    reclaim still closing happens outside the hold, bounded; a close that
    outlasts it reaches ``deliver`` unrestored, which refuses it. ``sender`` is
    None only for a runtime without workspaces to reclaim.
    """

    deadline = anyio.current_time() + RECLAIM_SETTLE_WAIT_SECONDS
    while True:
        async with hold():
            admitted, target = await admit()
            if sender is None or target is None:
                return await deliver(admitted, None)
            closing, restored = await _restore_held(
                sender, target, waiting=anyio.current_time() < deadline
            )
            if closing is None:
                return await deliver(admitted, restored)
            # Subscribed under the hold, so the closing workspace's next
            # advance cannot slip between this read and the wait.
            subscription = sender.subscribe(closing)
        try:
            with anyio.move_on_after(max(0.0, deadline - anyio.current_time())):
                await subscription.receive()
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()


async def _restore_held(
    sender: ReclaimedWorkspaceSender, target: ContextId, *, waiting: bool
) -> tuple[ContextId | None, ContextState | None]:
    """The Context to wait for, or the target's state after a restore.

    Each Context from the workspace down to the target may have been closed by
    Perdura on its own. They reopen ancestor-first, and one that somebody else
    closed keeps everything below it closed.
    """

    directory = await sender.directory_held()
    restored: ContextState | None = None
    for context_id in recorded_lineage(directory, target):
        if not sender.may_restore(directory, context_id):
            continue
        ports = sender.restore_ports(context_id)
        state = await ports.snapshot(context_id)
        if state.record.lifecycle is ContextLifecycle.OPEN:
            continue
        if not await was_reclaimed(state, ports.receipt):
            return None, None
        if state.record.lifecycle is ContextLifecycle.CLOSING:
            return (context_id if waiting else None), None
        await WorkspaceRestore(
            ports,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=WORKSPACE_RECLAIM_COMPONENT,
            ),
            clock=sender.command_time,
        ).restore_held(
            directory,
            context_id,
            state.record.revision,
            reclaimed_reopen_command_id(context_id, state.record.revision),
        )
        # The target as it now reads: the restored Context or one in it.
        restored = await ports.snapshot(target)
    return None, restored


async def reaching[A](admitted: A, target: ContextId) -> tuple[A, ContextId]:
    """An ``admit`` result for a sender whose target is known before the hold."""

    return admitted, target


class OperatorWorkspaceSenders(Protocol):
    def sender(self, call: MutationCallContext) -> ReclaimedWorkspaceSender:
        """The person's authority for one call's delivery to a workspace."""
        ...
