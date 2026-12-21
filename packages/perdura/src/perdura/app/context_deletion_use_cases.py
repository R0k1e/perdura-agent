"""Explicit, recoverable deletion of one closed Context subtree.

The Instance directory marks the whole subtree deleting before any file is
removed; every owner is retired before its root goes; a second Instance
command replaces the entries by identity tombstones. Each Command identity is
derived from the subtree root, so a retried request, from any caller, and the
Host-start resumption submit the same Commands and return the same result.
"""

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import Message
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.context_actor_access import (
    ContextDeletionBlocker,
    ContextDeletionRefusalReason,
    ContextDeletionRefused,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_lifecycle_use_cases import require_workspace_target
from perdura.kernel.context.code_run_state import (
    inference_public_id,
)
from perdura.kernel.context.inference_reading import historical_runs
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextProvisioningPhase,
    deletion_subtree,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    MARK_CONTEXTS_DELETED,
    MARK_CONTEXTS_DELETING,
    ContextsDeletionMarked,
    MarkContextsDeleted,
    MarkContextsDeleting,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import CommandId, ContextId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict
from returns.result import Result


class ContextDeletionRuntime(Protocol):
    def authorize_operator_call(self, call: BoundaryCallContext) -> None: ...
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    def directory(self) -> ContextDirectory: ...
    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    async def submit_instance(self, command: Command) -> AppendReceipt: ...
    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def read_instance_message(self, message_id: MessageId) -> Message | None: ...
    async def retire(self, context_id: ContextId) -> None:
        """Stop the Context's execution and owner and close its log."""
        ...

    async def remove_store(self, context_id: ContextId) -> None:
        """Remove the Context root through the layout authority."""
        ...

    async def quiesce(self, context_id: ContextId) -> None: ...
    async def backup(self, subtree: tuple[ContextId, ...]) -> None: ...
    async def backup_location(self, subtree: tuple[ContextId, ...]) -> str: ...

    def command_time(self) -> OccurredAt: ...


class ContextDeletion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    deleted_context_ids: tuple[ContextId, ...]


class DamagedContextDeletion(ContextDeletion):
    backup_location: str


def _command_id(step: str, root: ContextId) -> CommandId:
    return CommandId(derive_intent_digest("context.delete", step, str(root)))


_LIVE_OWNERS = frozenset({ContextLifecycle.OPEN, ContextLifecycle.CLOSING})


class ContextDeletionApplicationService(Protocol):
    async def delete(
        self, call: MutationCallContext, context_id: ContextId
    ) -> Result[ContextDeletion, BoundaryError]: ...

    async def delete_damaged(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        confirmed_workspace_id: ContextId,
        acknowledge_retained_private_backup: bool,
    ) -> Result[DamagedContextDeletion, BoundaryError]: ...


class ContextDeletionUseCases:
    def __init__(self, runtime: ContextDeletionRuntime) -> None:
        self._runtime = runtime

    async def delete(
        self, call: MutationCallContext, context_id: ContextId
    ) -> Result[ContextDeletion, BoundaryError]:
        """Delete a CLOSED Context and its subtree, or refuse with no change."""

        async def operate() -> ContextDeletion:
            self._runtime.authorize_operator_call(call.call)
            async with self._runtime.hold():
                subtree = await self._mark_deleting_held(context_id)
            await self._complete(subtree)
            return ContextDeletion(context_id=context_id, deleted_context_ids=subtree)

        return await boundary_result(operate)

    async def delete_closed(self, context_id: ContextId) -> tuple[ContextId, ...]:
        """Delete a CLOSED workspace subtree the person approved on Personal's card.

        The same deletion as the operator's; the person's answer on the card
        that named the workspace is its authorization.
        """

        async with self._runtime.hold():
            subtree = await self._mark_deleting_held(context_id)
        await self._complete(subtree)
        return subtree

    async def delete_damaged(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        confirmed_workspace_id: ContextId,
        acknowledge_retained_private_backup: bool,
    ) -> Result[DamagedContextDeletion, BoundaryError]:
        async def operate() -> DamagedContextDeletion:
            self._runtime.authorize_operator_call(call.call)
            if (
                confirmed_workspace_id != context_id
                or not acknowledge_retained_private_backup
            ):
                raise ValueError(
                    "Confirm the workspace identity and retained private backup"
                )
            async with self._runtime.hold():
                subtree = await self._mark_deleting_held(context_id, damaged=True)
                backup_location = await self._runtime.backup_location(subtree)
            await self._complete(subtree)
            return DamagedContextDeletion(
                context_id=context_id,
                deleted_context_ids=subtree,
                backup_location=backup_location,
            )

        return await boundary_result(operate)

    async def resume(self) -> tuple[ContextDeletion, ...]:
        """Complete every interrupted deletion; run before any owner opens."""

        directory = self._runtime.directory()
        deleting = frozenset(
            entry.intent.context_id
            for entry in directory.entries
            if entry.phase is ContextProvisioningPhase.DELETING
        )
        roots = tuple(
            entry.intent.context_id
            for entry in directory.entries
            if entry.intent.context_id in deleting
            and entry.intent.parent_context_id not in deleting
        )
        resumed: list[ContextDeletion] = []
        for root in roots:
            subtree = deletion_subtree(directory, root)
            await self._complete(subtree)
            resumed.append(
                ContextDeletion(context_id=root, deleted_context_ids=subtree)
            )
        return tuple(resumed)

    async def _mark_deleting_held(
        self,
        context_id: ContextId,
        *,
        damaged: bool = False,
    ) -> tuple[ContextId, ...]:
        directory = self._runtime.directory()
        if directory.tombstone(context_id) is not None:
            recorded = await self._recorded_subtree(context_id)
            if recorded is None:
                raise ContextDeletedError(context_id)
            if damaged:
                await self._runtime.backup_location(recorded)
            return recorded
        entry = directory.entry(context_id)
        if entry is None:
            raise ContextNotFoundError(context_id)
        if entry.phase is ContextProvisioningPhase.DELETING:
            subtree = deletion_subtree(directory, context_id)
            if damaged:
                await self._runtime.backup_location(subtree)
            return subtree
        if context_id == directory.personal_context_id:
            raise ContextDeletionRefused(
                reason=ContextDeletionRefusalReason.PERSONAL_ROOT,
                context_id=context_id,
                blockers=(),
            )
        require_workspace_target(directory, context_id)
        subtree = deletion_subtree(directory, context_id)
        if damaged:
            await self._require_damaged_member(context_id, subtree)
        else:
            await self._require_closed_members(context_id, subtree, directory)
        await self._require_no_live_reference(
            context_id, subtree, directory, require_complete=damaged
        )
        if damaged:
            for member in subtree:
                await self._runtime.quiesce(member)
            await self._runtime.backup(subtree)
        command_id = _command_id("deleting", context_id)
        await self._runtime.submit_instance(
            Command(
                command_id=command_id,
                name=MARK_CONTEXTS_DELETING,
                data=MarkContextsDeleting(
                    context_ids=subtree,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._runtime.command_time(),
                ),
            )
        )
        return subtree

    async def _require_damaged_member(
        self,
        context_id: ContextId,
        subtree: tuple[ContextId, ...],
    ) -> None:
        damaged = False
        for member in subtree:
            try:
                await self._runtime.snapshot(member)
            except ContextRuntimeUnavailableError:
                damaged = True
        if not damaged:
            raise ValueError("Use ordinary archive and delete for a readable workspace")

    async def _require_closed_members(
        self,
        context_id: ContextId,
        subtree: tuple[ContextId, ...],
        directory: ContextDirectory,
    ) -> None:
        blockers: list[ContextDeletionBlocker] = []
        for member in subtree:
            entry = directory.entry(member)
            if entry is None or entry.phase is not ContextProvisioningPhase.READY:
                blockers.append(
                    ContextDeletionBlocker(
                        context_id=member, lifecycle=ContextLifecycle.OPEN
                    )
                )
                continue
            state = await self._runtime.snapshot(member)
            if state.record.lifecycle is not ContextLifecycle.CLOSED:
                blockers.append(
                    ContextDeletionBlocker(
                        context_id=member, lifecycle=state.record.lifecycle
                    )
                )
        if blockers:
            raise ContextDeletionRefused(
                reason=ContextDeletionRefusalReason.MEMBER_NOT_CLOSED,
                context_id=context_id,
                blockers=tuple(blockers),
            )

    async def _require_no_live_reference(
        self,
        context_id: ContextId,
        subtree: tuple[ContextId, ...],
        directory: ContextDirectory,
        *,
        require_complete: bool = False,
    ) -> None:
        """Apply the live-reference rule to export references.

        An OPEN or CLOSING owner's references are live, and so are those its
        nonterminal Runs read at each Step; a CLOSED owner's are settled.
        """

        members = frozenset(subtree)
        blockers: list[ContextDeletionBlocker] = []
        for entry in directory.entries:
            owner = entry.intent.context_id
            if owner in members:
                continue
            if entry.phase is not ContextProvisioningPhase.READY:
                if require_complete:
                    raise ContextRuntimeUnavailableError(owner)
                continue
            state = await self._runtime.snapshot(owner)
            if state.record.lifecycle not in _LIVE_OWNERS:
                continue
            active_inference = state.code_runs.active_inference()
            live_runs = tuple(
                run.invocation.run_id
                for run in historical_runs(state)
                if run.phase not in SETTLED_RUN_PHASES
            ) + (
                ()
                if active_inference is None
                else (inference_public_id(active_inference.origin),)
            )
            for reference in state.references:
                if reference.source_context_id not in members:
                    continue
                for run_id in (None, *live_runs):
                    blockers.append(
                        ContextDeletionBlocker(
                            context_id=owner,
                            lifecycle=state.record.lifecycle,
                            run_id=run_id,
                            reference_id=reference.reference_id,
                            export_id=reference.export_id,
                            source_context_id=reference.source_context_id,
                        )
                    )
        if blockers:
            raise ContextDeletionRefused(
                reason=ContextDeletionRefusalReason.LIVE_REFERENCE,
                context_id=context_id,
                blockers=tuple(blockers),
            )

    async def _recorded_subtree(
        self, context_id: ContextId
    ) -> tuple[ContextId, ...] | None:
        receipt = await self._runtime.read_instance_command_receipt(
            _command_id("deleting", context_id)
        )
        if receipt is None:
            return None
        message = await self._runtime.read_instance_message(
            receipt.receipt.message_ids[0]
        )
        if message is None or not isinstance(message.data, ContextsDeletionMarked):
            raise ValueError(
                "A Context deletion receipt names no deletion Message; "
                f"context_id={context_id}"
            )
        return message.data.context_ids

    async def _complete(self, subtree: tuple[ContextId, ...]) -> None:
        directory = self._runtime.directory()
        if all(directory.tombstone(member) is not None for member in subtree):
            return
        for member in subtree:
            await self._runtime.retire(member)
        for member in subtree:
            await self._runtime.remove_store(member)
        command_id = _command_id("deleted", subtree[0])
        await self._runtime.submit_instance(
            Command(
                command_id=command_id,
                name=MARK_CONTEXTS_DELETED,
                data=MarkContextsDeleted(
                    context_ids=subtree,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._runtime.command_time(),
                ),
            )
        )


__all__ = [
    "ContextDeletion",
    "ContextDeletionApplicationService",
    "ContextDeletionRuntime",
    "ContextDeletionUseCases",
    "DamagedContextDeletion",
]
