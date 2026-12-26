"""Authenticated operator closure over the canonical Context owner."""

from contextlib import AbstractAsyncContextManager
from typing import Protocol

import anyio
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    MutationCallContext,
    TimeoutBoundaryError,
    boundary_result,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextLogAdvanceSubscription,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.reclaimed_workspace_reopening import was_reclaimed
from perdura.app.workspace_restore import WorkspaceRestore, WorkspaceRestorePorts
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    encode_message_log_cursor,
)
from perdura.kernel.context.lifecycle_commands import (
    OPERATOR_LIFECYCLE_COMPONENT,
    REOPEN_CONTEXT,
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ContextLineage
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
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field
from returns.result import Failure, Result


class ContextLifecycleRuntime(Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    async def now(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow: ...
    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory: ...
    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None: ...
    async def require_context_access_held(self, context_id: ContextId) -> None: ...
    async def lineage_for_held(self, state: ContextNow) -> ContextLineage: ...
    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...
    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...
    def command_time(self) -> OccurredAt: ...
    async def request_close_reconciliation(self, context_id: ContextId) -> None: ...


def require_workspace_target(
    directory: ContextDirectory, context_id: ContextId
) -> None:
    """Refuse a user-plane target that is not a personal-child workspace."""

    entry = directory.entry(context_id)
    if entry is None:
        if directory.tombstone(context_id) is not None:
            raise ContextDeletedError(context_id)
        raise ContextNotFoundError(context_id)
    if entry.intent.layer is not AgentRole.WORKSPACE:
        raise ContextAccessDenied("User lifecycle addresses a workspace")


class ContextLifecycleReading(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    revision: int = Field(ge=0)
    lifecycle: ContextLifecycle
    cursor: MessageLogCursor


def _lifecycle_reading(state: ContextNow) -> ContextLifecycleReading:
    return ContextLifecycleReading(
        context_id=state.record.context_id,
        revision=state.record.revision,
        lifecycle=state.record.lifecycle,
        cursor=encode_message_log_cursor(
            state.position, context_id=state.record.context_id
        ),
    )


class WorkspaceListItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: ContextId
    title: str | None
    instructions: str
    revision: int = Field(ge=0)
    lifecycle: ContextLifecycle
    cursor: MessageLogCursor


class UnavailableListItem(BaseModel):
    """A Context a list names beside its items because it cannot open."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    parent_context_id: ContextId | None
    layer: AgentRole
    title: str | None
    unavailable_context_id: ContextId
    cause: ContextUnavailableCause | None
    failure: ContextOwnerFailure | None
    plugins: tuple[str, ...]


class WorkspaceListReading(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[WorkspaceListItem, ...]
    unavailable: tuple[UnavailableListItem, ...] = ()


class ContextListItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    parent_context_id: ContextId | None
    layer: AgentRole
    title: str | None
    instructions: str
    lifecycle: ContextLifecycle


class ContextListReading(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[ContextListItem, ...]
    unavailable: tuple[UnavailableListItem, ...] = ()


def context_layer(directory: ContextDirectory, context_id: ContextId) -> AgentRole:
    """The layer the Context recorded when it was created."""

    entry = directory.entry(context_id)
    if entry is None:
        raise ContextNotFoundError(context_id)
    return entry.intent.layer


class ContextLifecycleUseCases:
    def __init__(
        self, runtime: ContextLifecycleRuntime, *, wait_timeout_seconds: float
    ) -> None:
        if wait_timeout_seconds <= 0:
            raise ValueError("Context close wait timeout must be positive")
        self._runtime = runtime
        self._wait_timeout_seconds = wait_timeout_seconds

    async def read(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        wait_for_closed: bool = False,
    ) -> Result[ContextLifecycleReading, BoundaryError]:
        result = await boundary_result(lambda: self._snapshot(call, context_id))
        if isinstance(result, Failure) or not wait_for_closed:
            return result.map(_lifecycle_reading)
        if result.unwrap().record.lifecycle is ContextLifecycle.CLOSING:
            notified = await boundary_result(
                lambda: self._runtime.request_close_reconciliation(context_id)
            )
            if isinstance(notified, Failure):
                return Failure(notified.failure())
        return (await self._wait_result(call, context_id)).map(_lifecycle_reading)

    async def read_workspace(
        self,
        call: BoundaryCallContext,
        workspace_id: ContextId,
        *,
        wait_for_archived: bool = False,
    ) -> Result[ContextLifecycleReading, BoundaryError]:
        gated = await boundary_result(
            lambda: self._require_workspace(call, workspace_id)
        )
        if isinstance(gated, Failure):
            return Failure(gated.failure())
        return await self.read(call, workspace_id, wait_for_closed=wait_for_archived)

    async def list_workspaces(
        self, call: BoundaryCallContext
    ) -> Result[WorkspaceListReading, BoundaryError]:
        async def list_items() -> WorkspaceListReading:
            directory = await self._runtime.snapshot_directory(call)
            items: list[WorkspaceListItem] = []
            unavailable: list[UnavailableListItem] = []
            for entry in directory.entries:
                if (
                    entry.phase is not ContextProvisioningPhase.READY
                    or entry.intent.layer is not AgentRole.WORKSPACE
                ):
                    continue
                try:
                    state = await self._snapshot(call, entry.intent.context_id)
                except ContextRuntimeUnavailableError as error:
                    unavailable.append(await self._unavailable(call, entry, error))
                    continue
                reading = _lifecycle_reading(state)
                items.append(
                    WorkspaceListItem(
                        workspace_id=reading.context_id,
                        title=state.record.title,
                        instructions=state.record.instructions,
                        revision=reading.revision,
                        lifecycle=reading.lifecycle,
                        cursor=reading.cursor,
                    )
                )
            return WorkspaceListReading(
                items=tuple(items), unavailable=tuple(unavailable)
            )

        return await boundary_result(list_items)

    async def list_contexts(
        self, call: BoundaryCallContext
    ) -> Result[ContextListReading, BoundaryError]:
        async def list_items() -> ContextListReading:
            directory = await self._runtime.snapshot_directory(call)
            items: list[ContextListItem] = []
            unavailable: list[UnavailableListItem] = []
            for entry in directory.entries:
                if entry.phase is not ContextProvisioningPhase.READY:
                    continue
                try:
                    state = await self._snapshot(call, entry.intent.context_id)
                except ContextRuntimeUnavailableError as error:
                    unavailable.append(await self._unavailable(call, entry, error))
                    continue
                items.append(
                    ContextListItem(
                        context_id=state.record.context_id,
                        parent_context_id=entry.intent.parent_context_id,
                        layer=context_layer(directory, entry.intent.context_id),
                        title=state.record.title,
                        instructions=state.record.instructions,
                        lifecycle=state.record.lifecycle,
                    )
                )
            return ContextListReading(
                items=tuple(items), unavailable=tuple(unavailable)
            )

        return await boundary_result(list_items)

    async def _unavailable(
        self,
        call: BoundaryCallContext,
        entry: ContextDirectoryEntry,
        error: ContextRuntimeUnavailableError,
    ) -> UnavailableListItem:
        intent = entry.intent
        cause, failure, plugins = error.seen_from(intent.context_id)
        title = await self._runtime.stored_title(call, intent.context_id)
        return UnavailableListItem(
            context_id=intent.context_id,
            parent_context_id=intent.parent_context_id,
            layer=intent.layer,
            # Its own record may be unreadable; then the name it was created with.
            title=title or intent.title,
            unavailable_context_id=error.context_id,
            cause=cause,
            failure=failure,
            plugins=plugins,
        )

    async def request_close(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        expected_revision: int,
        *,
        wait_for_closed: bool = False,
        archive_workspace: bool = False,
    ) -> Result[ContextLifecycleReading, BoundaryError]:
        async def request() -> ContextNow:
            async with self._runtime.hold():
                if archive_workspace:
                    await self._require_workspace(call.call, context_id)
                state = await self._snapshot(call.call, context_id)
                command_id = derive_ingress_command_id(
                    call.idempotency_key, REQUEST_CONTEXT_CLOSE
                )
                receipt = await self._runtime.read_command_receipt(
                    call.call, context_id, command_id
                )

                if receipt is None and not (
                    archive_workspace
                    and await was_reclaimed(
                        state, _OperatorRestorePorts(self._runtime, call).receipt
                    )
                ):
                    await self._runtime.require_context_access_held(context_id)
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=REQUEST_CONTEXT_CLOSE,
                        data=RequestContextClose(
                            context_id=context_id,
                            expected_revision=expected_revision,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=OPERATOR_LIFECYCLE_COMPONENT,
                            ),
                        ),
                    ),
                )
                return await self._snapshot(call.call, context_id)

        async def request_and_notify() -> ContextNow:
            state = await request()
            await self._runtime.request_close_reconciliation(context_id)
            return state

        result = await boundary_result(request_and_notify)
        if isinstance(result, Failure) or not wait_for_closed:
            return result.map(_lifecycle_reading)
        return (await self._wait_result(call.call, context_id)).map(_lifecycle_reading)

    async def archive(
        self,
        call: MutationCallContext,
        workspace_id: ContextId,
        expected_revision: int,
        *,
        wait_for_archived: bool = False,
    ) -> Result[ContextLifecycleReading, BoundaryError]:
        return await self.request_close(
            call,
            workspace_id,
            expected_revision,
            wait_for_closed=wait_for_archived,
            archive_workspace=True,
        )

    async def reopen(
        self, call: MutationCallContext, context_id: ContextId, expected_revision: int
    ) -> Result[ContextLifecycleReading, BoundaryError]:
        async def transition() -> ContextNow:
            async with self._runtime.hold():
                return await self._restore(call).reopen_held(
                    context_id,
                    expected_revision,
                    derive_ingress_command_id(call.idempotency_key, REOPEN_CONTEXT),
                )

        return (await boundary_result(transition)).map(_lifecycle_reading)

    async def restore(
        self,
        call: MutationCallContext,
        workspace_id: ContextId,
        expected_revision: int,
    ) -> Result[ContextLifecycleReading, BoundaryError]:
        async def transition() -> ContextNow:
            async with self._runtime.hold():
                directory = await self._runtime.snapshot_directory(call.call)
                require_workspace_target(directory, workspace_id)
                return await self._restore(call).restore_held(
                    directory,
                    workspace_id,
                    expected_revision,
                    derive_ingress_command_id(call.idempotency_key, REOPEN_CONTEXT),
                )

        return (await boundary_result(transition)).map(_lifecycle_reading)

    async def _require_workspace(
        self, call: BoundaryCallContext, workspace_id: ContextId
    ) -> None:
        require_workspace_target(
            await self._runtime.snapshot_directory(call), workspace_id
        )

    def _restore(self, call: MutationCallContext) -> WorkspaceRestore:
        return WorkspaceRestore(
            _OperatorRestorePorts(self._runtime, call),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=OPERATOR_LIFECYCLE_COMPONENT,
            ),
            clock=self._runtime.command_time,
        )

    async def _wait_result(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[ContextNow, BoundaryError]:
        waited: Result[ContextNow, BoundaryError] | None = None
        with anyio.move_on_after(self._wait_timeout_seconds):
            waited = await boundary_result(lambda: self._wait_closed(call, context_id))
        if waited is None:
            return Failure(
                TimeoutBoundaryError(
                    problem=BoundaryProblem(
                        message="Context close has not completed within the wait deadline"
                    )
                )
            )
        return waited

    async def _snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        state = await self._runtime.now(call, context_id)
        if state.record.context_id != context_id:
            raise ValueError("Context lifecycle read returned another owner")
        return state

    async def _wait_closed(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        subscription = self._runtime.subscribe(context_id)
        try:
            while True:
                state = await self._snapshot(call, context_id)
                if state.record.lifecycle is ContextLifecycle.CLOSED:
                    return state
                if state.record.lifecycle is not ContextLifecycle.CLOSING:
                    raise ValueError("Context is not closing")
                await subscription.receive()
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()


class _OperatorRestorePorts:
    def __init__(
        self, runtime: ContextLifecycleRuntime, call: MutationCallContext
    ) -> None:
        self._runtime = runtime
        self._call = call

    async def now(self, context_id: ContextId) -> ContextNow:
        state = await self._runtime.now(self._call.call, context_id)
        if state.record.context_id != context_id:
            raise ValueError("Context lifecycle read returned another owner")
        return state

    async def receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self._runtime.read_command_receipt(
            self._call.call, context_id, command_id
        )

    async def lineage(self, state: ContextNow) -> ContextLineage:
        return await self._runtime.lineage_for_held(state)

    async def submit(self, context_id: ContextId, command: Command) -> None:
        await self._runtime.submit(self._call, context_id, command)


class ReclaimedWorkspaceMessages:
    """The person's authority in the one delivery entry to a workspace."""

    def __init__(self, runtime: ContextLifecycleRuntime) -> None:
        self._runtime = runtime

    def sender(self, call: MutationCallContext) -> "_OperatorWorkspaceSender":
        return _OperatorWorkspaceSender(self._runtime, call)


class _OperatorWorkspaceSender:
    def __init__(
        self, runtime: ContextLifecycleRuntime, call: MutationCallContext
    ) -> None:
        self._runtime = runtime
        self._call = call

    async def directory_held(self) -> ContextDirectory:
        return await self._runtime.snapshot_directory(self._call.call)

    def may_restore(self, directory: ContextDirectory, workspace_id: ContextId) -> bool:
        del directory, workspace_id
        return True

    def restore_ports(self, workspace_id: ContextId) -> WorkspaceRestorePorts:
        del workspace_id
        return _OperatorRestorePorts(self._runtime, self._call)

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self._runtime.subscribe(context_id)

    def command_time(self) -> OccurredAt:
        return self._runtime.command_time()
