"""Restore a closed workspace with the agents its archive cascade closed.

The one restore authority: the operator surfaces and Personal's Agent reopen
both run it under the admission hold, each through its own access ports.
"""

from collections.abc import Callable
from typing import Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import MessageSource
from perdura.app.context_run_closing import cascade_close_command_id
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.lifecycle_commands import REOPEN_CONTEXT, ReopenContext
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.identities import CommandId, ContextId, OccurredAt


class WorkspaceRestorePorts(Protocol):
    """Held reads and writes one restore caller is authorized to make."""

    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    async def receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def lineage(self, state: ContextState) -> ContextLineage: ...
    async def submit(self, context_id: ContextId, command: Command) -> None: ...


def archive_cascade_revision(lifecycle: ContextLifecycle, revision: int) -> int | None:
    """Closing revision the archive cascade used to identify descendant closes.

    Only finalize increments metadata while CLOSING, so a CLOSED revision is
    that closing revision plus one. Reopen increments once more.
    """

    if lifecycle is ContextLifecycle.CLOSED and revision >= 1:
        return revision - 1
    if lifecycle is ContextLifecycle.OPEN and revision >= 2:
        return revision - 2
    return None


def _ancestor_first_descendants(
    directory: ContextDirectory, workspace_id: ContextId
) -> tuple[ContextId, ...]:
    parents = {
        entry.intent.context_id: entry.intent.parent_context_id
        for entry in directory.entries
    }

    def depth(context_id: ContextId) -> int:
        steps = 0
        current = context_id
        while current != workspace_id:
            parent = parents.get(current)
            if parent is None:
                raise LookupError("Workspace descendant is absent from the directory")
            current = parent
            steps += 1
        return steps

    return tuple(sorted(directory.descendant_context_ids(workspace_id), key=depth))


class WorkspaceRestore:
    def __init__(
        self,
        ports: WorkspaceRestorePorts,
        *,
        source: MessageSource,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._ports = ports
        self._source = source
        self._clock = clock

    async def reopen_held(
        self, context_id: ContextId, expected_revision: int, command_id: CommandId
    ) -> ContextState:
        """Reopen one closed Context whose ancestors are open."""

        current = await self._ports.snapshot(context_id)
        receipt = await self._ports.receipt(context_id, command_id)
        if receipt is None and current.record.revision != expected_revision:
            raise ContextCommandRefused("Context lifecycle revision is stale")
        await self._ports.submit(
            context_id,
            Command(
                command_id=command_id,
                name=REOPEN_CONTEXT,
                data=ReopenContext(
                    context_id=context_id,
                    expected_revision=expected_revision,
                    lineage=await self._ports.lineage(current),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=self._source,
                ),
            ),
        )
        return await self._ports.snapshot(context_id)

    async def restore_held(
        self,
        directory: ContextDirectory,
        workspace_id: ContextId,
        expected_revision: int,
        command_id: CommandId,
    ) -> ContextState:
        """Reopen the workspace, then each agent its archive cascade closed.

        A retry of a committed restore finishes the cascade; an agent closed
        independently of that cascade stays closed.
        """

        current = await self._ports.snapshot(workspace_id)
        if current.record.lifecycle is ContextLifecycle.CLOSED:
            current = await self.reopen_held(
                workspace_id, expected_revision, command_id
            )
        elif current.record.lifecycle is ContextLifecycle.OPEN:
            if await self._ports.receipt(workspace_id, command_id) is not None:
                current = await self.reopen_held(
                    workspace_id, expected_revision, command_id
                )
            elif current.record.revision != expected_revision:
                raise ContextCommandRefused("Context lifecycle revision is stale")
        else:
            raise ContextCommandRefused("Only a closed workspace can be restored")
        close_requested_revision = archive_cascade_revision(
            current.record.lifecycle, current.record.revision
        )
        if close_requested_revision is None:
            return current
        for descendant_id in _ancestor_first_descendants(directory, workspace_id):
            cascade_id = cascade_close_command_id(
                workspace_id, close_requested_revision, descendant_id
            )
            if await self._ports.receipt(descendant_id, cascade_id) is None:
                continue
            descendant = await self._ports.snapshot(descendant_id)
            if descendant.record.lifecycle is ContextLifecycle.OPEN:
                continue
            if descendant.record.lifecycle is not ContextLifecycle.CLOSED:
                raise ContextCommandRefused(
                    "Workspace restore requires every cascade-closed agent to be closed"
                )
            await self.reopen_held(
                descendant_id,
                descendant.record.revision,
                CommandId(
                    derive_intent_digest(
                        "workspace.restore.cascade",
                        str(workspace_id),
                        str(close_requested_revision),
                        str(descendant_id),
                    )
                ),
            )
        return await self._ports.snapshot(workspace_id)
