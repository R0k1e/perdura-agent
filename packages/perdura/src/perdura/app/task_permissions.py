"""List and revoke per-task sandbox grants over each open Context's grant row."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import NamedTuple, Protocol

import anyio
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    MutationCallContext,
    authorize_operator_call,
)
from perdura.app.context_actor_access import (
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_row_reads import abandonable_reads
from perdura.kernel.context.current_state_records import ContextWorkspaceGrants
from perdura.kernel.context.display_title import context_display_title
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import WORKSPACE_GRANTS
from perdura.kernel.context.workspace_grants import (
    REVOKE_WORKSPACE_GRANT,
    ContextWorkspaceGrantRevoked,
    RevokeWorkspaceGrant,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

_LAYER_ORDER = {AgentRole.PERSONAL: 0, AgentRole.WORKSPACE: 1}
_MAX_CONCURRENT_CONTEXT_READS = 16
_CONTEXT_READ_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class TaskPermissionEntry:
    entry: AlwaysAllowEntry
    granted_at: OccurredAt | None = None


@dataclass(frozen=True)
class ContextTaskPermissions:
    context_id: ContextId
    display_name: str
    layer: AgentRole
    parent_context_id: ContextId | None = None
    workspace_context_id: ContextId | None = None
    entries: tuple[TaskPermissionEntry, ...] = ()


@dataclass(frozen=True)
class UnreadableTaskPermissionContext:
    context_id: ContextId
    title: str | None = None
    opening: bool = False
    unavailable_context_id: ContextId | None = None
    cause: ContextUnavailableCause | None = None
    failure: ContextOwnerFailure | None = None
    plugins: tuple[str, ...] = ()


@dataclass(frozen=True)
class TaskPermissionsListing:
    contexts: tuple[ContextTaskPermissions, ...] = ()
    unavailable: tuple[UnreadableTaskPermissionContext, ...] = ()


@dataclass(frozen=True)
class TaskPermissionRevocation:
    context_id: ContextId
    entry: AlwaysAllowEntry
    revoked: bool


class TaskPermissionsRuntime(Protocol):
    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory: ...

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT: ...

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None: ...

    def hold(self) -> AbstractAsyncContextManager[None]: ...

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

    def command_time(self) -> OccurredAt: ...


class _GrantRow(NamedTuple):
    context: ContextMetadata
    grants: ContextWorkspaceGrants | None


def _read_grant_row(rows: ContextRows) -> _GrantRow:
    return _GrantRow(
        context=rows.context,
        grants=rows.get(WORKSPACE_GRANTS, "singleton"),
    )


def _workspace_of(
    context_id: ContextId, entries: Mapping[ContextId, ContextDirectoryEntry]
) -> ContextId | None:
    current: ContextId | None = context_id
    while current is not None:
        entry = entries.get(current)
        if entry is None or entry.intent.layer is AgentRole.PERSONAL:
            return None
        if entry.intent.layer is AgentRole.WORKSPACE:
            return current
        current = entry.intent.parent_context_id
    return None


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("context-settings"),
    )


async def read_task_permissions(
    runtime: TaskPermissionsRuntime,
    call: BoundaryCallContext,
    *,
    max_concurrency: int = _MAX_CONCURRENT_CONTEXT_READS,
    read_timeout_seconds: float = _CONTEXT_READ_TIMEOUT_SECONDS,
) -> TaskPermissionsListing:
    """Read each open Context's workspace grants row concurrently.

    Reads only stored metadata and grant rows through ``runtime.read`` without
    opening a Context owner, starting an execution process, or waking an idle
    or asleep Agent. Ready Contexts are read concurrently up to
    ``max_concurrency`` with an independent ``read_timeout_seconds`` budget per
    Context so one non-answering Context cannot hold back the others: a read
    past its budget is left to its thread. A Context deleted meanwhile has no
    permissions to list.
    """

    authorize_operator_call(call)
    directory = await runtime.snapshot_directory(call)
    entries_by_id = {entry.intent.context_id: entry for entry in directory.entries}
    ordered = sorted(
        directory.entries,
        key=lambda item: (
            _LAYER_ORDER.get(item.intent.layer, 2),
            str(item.intent.context_id),
        ),
    )
    results: list[ContextTaskPermissions | UnreadableTaskPermissionContext | None] = [
        None
    ] * len(ordered)
    limiter = anyio.CapacityLimiter(max(1, max_concurrency))

    async def _read_one(index: int, entry: ContextDirectoryEntry) -> None:
        context_id = entry.intent.context_id
        async with limiter:
            try:
                with abandonable_reads(), anyio.fail_after(read_timeout_seconds):
                    row = await runtime.read(call, context_id, _read_grant_row)
            except ContextRuntimeUnavailableError as error:
                cause, failure, plugins = error.seen_from(context_id)
                title = entry.intent.title
                try:
                    with (
                        abandonable_reads(),
                        anyio.fail_after(read_timeout_seconds),
                    ):
                        found_title = await runtime.stored_title(call, context_id)
                except (ContextDeletedError, ContextNotFoundError):
                    return
                except (ContextRuntimeUnavailableError, TimeoutError, OSError):
                    found_title = None
                if found_title:
                    title = found_title
                results[index] = UnreadableTaskPermissionContext(
                    context_id=context_id,
                    title=title,
                    opening=False,
                    unavailable_context_id=error.context_id,
                    cause=cause,
                    failure=failure,
                    plugins=plugins,
                )
                return
            except (ContextDeletedError, ContextNotFoundError):
                return
            except (TimeoutError, OSError):
                results[index] = UnreadableTaskPermissionContext(
                    context_id=context_id,
                    title=entry.intent.title,
                    opening=False,
                    unavailable_context_id=context_id,
                )
                return
        if row.context.lifecycle is not ContextLifecycle.OPEN:
            return
        if row.grants is None:
            return
        results[index] = ContextTaskPermissions(
            context_id=context_id,
            display_name=context_display_title(row.context),
            layer=row.context.layer,
            parent_context_id=row.context.parent_context_id,
            workspace_context_id=_workspace_of(context_id, entries_by_id),
            entries=tuple(
                TaskPermissionEntry(entry=item, granted_at=at)
                for item, at in row.grants.items()
            ),
        )

    async with anyio.create_task_group() as task_group:
        for index, entry in enumerate(ordered):
            if entry.phase is ContextProvisioningPhase.DELETING:
                continue
            if entry.phase is not ContextProvisioningPhase.READY:
                results[index] = UnreadableTaskPermissionContext(
                    context_id=entry.intent.context_id,
                    title=entry.intent.title,
                    opening=True,
                )
                continue
            task_group.start_soon(_read_one, index, entry)

    contexts = tuple(
        item for item in results if isinstance(item, ContextTaskPermissions)
    )
    unavailable = tuple(
        item for item in results if isinstance(item, UnreadableTaskPermissionContext)
    )
    return TaskPermissionsListing(
        contexts=contexts,
        unavailable=unavailable,
    )


async def revoke_context_task_permission(
    runtime: TaskPermissionsRuntime,
    call: MutationCallContext,
    context_id: ContextId,
    entry: AlwaysAllowEntry,
) -> TaskPermissionRevocation:
    """Commit revocation of one exact workspace grant.

    The Context's row is the only authority for it, so the commit itself is
    what takes the permission back.
    """

    authorize_operator_call(call.call)
    command_id = derive_ingress_command_id(call.idempotency_key, REVOKE_WORKSPACE_GRANT)
    message_id = derive_message_id(command_id, 0)
    async with runtime.hold():
        receipt = await runtime.submit(
            call,
            context_id,
            Command(
                command_id=command_id,
                name=REVOKE_WORKSPACE_GRANT,
                data=RevokeWorkspaceGrant(
                    context_id=context_id,
                    entry=entry,
                    message_id=message_id,
                    occurred_at=runtime.command_time(),
                    source=_source(),
                ),
            ),
        )
        stored_id = stored_message_id(command_id, receipt.message_ids)
        if stored_id is None:
            raise RuntimeError(
                "Workspace grant revocation receipt does not identify its canonical fact"
            )
        positioned = await runtime.get_message(context_id, stored_id)
        if (
            positioned is None
            or positioned[2].meta.id != stored_id
            or not isinstance(positioned[2].data, ContextWorkspaceGrantRevoked)
            or positioned[2].data.context_id != context_id
        ):
            raise RuntimeError(
                "Workspace grant revocation fact could not be read back after commit"
            )
        revoked = positioned[2].data.removed
    return TaskPermissionRevocation(
        context_id=context_id,
        entry=entry,
        revoked=revoked,
    )
