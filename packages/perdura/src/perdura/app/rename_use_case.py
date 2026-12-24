"""Retitle a Context through the shared operator use case."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from perdura.abi.context import ContextTitleSource
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    MutationCallContext,
    UnauthenticatedBoundaryError,
    boundary_result,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.reclaimed_workspace_reopening import (
    OperatorWorkspaceSenders,
    deliver_to_workspace,
    reaching,
)
from perdura.contracts.context_metadata import ContextMetadataResult
from perdura.kernel.context.display_title import project_context_title
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
    ContextMetadataChanged,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from returns.result import Failure, Result

_OPERATOR_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context.rename.operator"),
)


class RenameRuntime(Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    def command_time(self) -> OccurredAt: ...
    async def snapshot(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...


class RenameApplicationService(Protocol):
    async def retitle_context(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        *,
        expected_revision: int,
        title: str | None = None,
        instructions: str | None = None,
    ) -> Result[ContextMetadataResult, BoundaryError]: ...


def _unauthenticated() -> Failure[BoundaryError]:
    return Failure(
        UnauthenticatedBoundaryError(
            problem=BoundaryProblem(message="Authentication is required.")
        )
    )


class RenameUseCases:
    def __init__(
        self,
        runtime: RenameRuntime,
        *,
        reopen_reclaimed: OperatorWorkspaceSenders | None = None,
    ) -> None:
        self._runtime = runtime
        self._reopen_reclaimed = reopen_reclaimed

    async def retitle_context(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        *,
        expected_revision: int,
        title: str | None = None,
        instructions: str | None = None,
    ) -> Result[ContextMetadataResult, BoundaryError]:
        if call.call.principal_id is None:
            return _unauthenticated()

        async def write() -> ContextMetadataResult:
            command_id = derive_ingress_command_id(
                call.idempotency_key, CHANGE_CONTEXT_METADATA
            )
            message_id = derive_message_id(command_id, 0)

            async def change(
                restored: ContextState | None,
            ) -> tuple[PositionedMessage | None, AgentRole]:
                # A person who renames or revises a workspace Perdura reclaimed
                # reopens it, as a message does. A revision they read just before
                # the reclaim, while it closed, or once it closed changed only by
                # that reclaim; the restore just advanced it once more.
                revision = expected_revision
                if restored is not None:
                    closed = restored.record.revision - 1
                    if closed - 2 <= expected_revision <= closed:
                        revision = restored.record.revision
                state = (
                    await self._runtime.snapshot(call.call, context_id)
                    if restored is None
                    else restored
                )
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CHANGE_CONTEXT_METADATA,
                        data=ChangeContextMetadata(
                            context_id=context_id,
                            expected_revision=revision,
                            title=title,
                            title_source=ContextTitleSource.MANUAL,
                            instructions=instructions,
                            message_id=message_id,
                            occurred_at=self._runtime.command_time(),
                            source=_OPERATOR_SOURCE,
                        ),
                    ),
                )
                receipt = await self._runtime.get_message(context_id, message_id)
                return receipt, state.record.layer

            positioned, layer = await deliver_to_workspace(
                self._runtime.hold,
                None
                if self._reopen_reclaimed is None
                else self._reopen_reclaimed.sender(call),
                lambda: reaching(None, context_id),
                lambda _admitted, restored: change(restored),
            )
            # The committed fact answers a replay exactly as it answered the
            # first call, whatever changed since.
            if positioned is None:
                raise ContextRuntimeUnavailableError(context_id)
            message = positioned[2]
            fact = message.data
            if (
                message.meta.name != CONTEXT_METADATA_CHANGED
                or not isinstance(fact, ContextMetadataChanged)
                or fact.context_id != context_id
                or fact.instructions is None
            ):
                raise ValueError("Rename receipt does not identify this mutation")
            return ContextMetadataResult(
                context_id=context_id,
                title=project_context_title(
                    context_id, layer, fact.title, fact.title_source, fact.instructions
                ),
                instructions=fact.instructions,
                revision=fact.expected_revision + 1,
                title_source=fact.title_source,
            )

        return await boundary_result(write)


__all__ = ["RenameApplicationService", "RenameRuntime", "RenameUseCases"]
