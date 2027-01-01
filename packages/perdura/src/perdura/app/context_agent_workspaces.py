"""Personal operates a workspace as the person does: title, instructions, subscriptions, deletion.

Each operation reaches a direct child of Personal through Personal's own
AgentHandle and submits the same Context command the person's surfaces submit.
Deletion is answered by the person on a card that names the workspace; this
service only performs it once the card is answered.
"""

from collections.abc import Callable
from typing import Protocol

from perdura.abi.context import ContextLifecycle, ContextTitleSource
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.reclaimed_workspace_reopening import (
    ReclaimedWorkspaceSender,
    deliver_to_workspace,
    reaching,
)
from perdura.kernel.context.display_title import project_context_title
from perdura.kernel.context.events.commands import (
    cancel_subscription_command,
    ended_before_cancel,
)
from perdura.kernel.context.events.subscription_reads import readable_subscription
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import CommandId, ContextId, OccurredAt
from pydantic import BaseModel, ConfigDict


class WorkspaceDeletionPort(Protocol):
    async def delete_closed(self, context_id: ContextId) -> tuple[ContextId, ...]:
        """Delete a CLOSED workspace subtree, or refuse with no change."""
        ...


class WorkspaceDeletionTarget(BaseModel):
    """The workspace a deletion card names, frozen before the person answers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    title: str


def _command_id(kind: str, caller: ContextCaller, context_id: ContextId) -> CommandId:
    return CommandId(
        derive_intent_digest(kind, caller.model_dump_json(), str(context_id))
    )


def _title(state: ContextNow) -> str:
    record = state.record
    return project_context_title(
        record.context_id,
        record.layer,
        record.title,
        record.title_source,
        record.instructions,
    )


def _reading(state: ContextNow) -> JsonObject:
    return {
        "context_id": state.record.context_id,
        "title": _title(state),
        "instructions": state.record.instructions,
        "lifecycle": state.record.lifecycle.value,
        "revision": state.record.revision,
    }


def require_personal_workspace(
    directory: ContextDirectory, caller: ContextCaller, context_id: ContextId
) -> None:
    """Refuse unless Personal calls on one of the workspaces directly below it."""

    if directory.tombstone(context_id) is not None:
        raise ContextDeletedError(context_id)
    caller_entry = directory.entry(caller.context_id)
    target = directory.entry(context_id)
    if (
        caller_entry is None
        or caller_entry.intent.layer is not AgentRole.PERSONAL
        or target is None
        or target.intent.layer is not AgentRole.WORKSPACE
        or target.intent.parent_context_id != caller.context_id
    ):
        raise ContextAccessDenied(
            "Only the Personal Agent operates a workspace, and only one directly below it"
        )


class ContextAgentWorkspaces:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        directory: Callable[[], ContextDirectory],
        clock: Callable[[], OccurredAt],
        senders: Callable[[ContextCaller], ReclaimedWorkspaceSender],
        deletion: Callable[[], WorkspaceDeletionPort],
    ) -> None:
        self._access = access
        self._coordinator = coordinator
        self._directory = directory
        self._clock = clock
        self._senders = senders
        self._deletion = deletion

    async def change(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation,
        *,
        context_id: ContextId,
        arguments: JsonObject,
        title: str | None = None,
        instructions: str | None = None,
    ) -> JsonObject:
        """Rename a workspace or revise its instructions, as the person's rename does.

        A workspace Perdura reclaimed reopens first, as for a message; one the
        person archived stays closed and the change is refused.
        """

        command_id = _command_id(f"context.agent.{operation.value}", caller, context_id)

        async def deliver(_admitted: None, restored: ContextNow | None) -> JsonObject:
            state = (
                restored
                if restored is not None
                else await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            )
            receipt = await self._access.read_target_command_receipt(
                caller, context_id, command_id
            )
            if receipt is None:
                await self._access.submit_target(
                    caller,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CHANGE_CONTEXT_METADATA,
                        data=ChangeContextMetadata(
                            context_id=context_id,
                            expected_revision=state.record.revision,
                            title=title,
                            title_source=ContextTitleSource.MANUAL,
                            instructions=instructions,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._clock(),
                            source=EndpointMessageSource(
                                kind=MessageSourceKind.ENDPOINT,
                                endpoint_id=context_endpoint_id(caller.context_id),
                            ),
                        ),
                    ),
                )
            return _reading(
                await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            )

        async def admit() -> tuple[None, ContextId]:
            await self._access.validate_call(caller, operation, arguments)
            require_personal_workspace(self._directory(), caller, context_id)
            return await reaching(None, context_id)

        return await deliver_to_workspace(
            self._coordinator.hold, self._senders(caller), admit, deliver
        )

    async def cancel_subscription(
        self,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        subscription_id: SubscriptionId,
        arguments: JsonObject,
    ) -> JsonObject:
        """Cancel a subscription of the workspace, as the person's cancel does."""

        operation = ContextHostOperation.CANCEL_SUBSCRIPTION
        async with self._coordinator.hold():
            await self._access.validate_call(caller, operation, arguments)
            require_personal_workspace(self._directory(), caller, context_id)
            await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            record = await self._access.read(
                context_id, lambda rows: readable_subscription(rows, subscription_id)
            )
            if record is None:
                raise LookupError(
                    f"This workspace has no subscription {subscription_id!r}; "
                    "its state() lists active_subscriptions"
                )
            ended = ended_before_cancel(record)
            if not ended:
                await self._access.submit_target(
                    caller,
                    context_id,
                    cancel_subscription_command(
                        _command_id(f"context.{operation.value}", caller, context_id),
                        subscription_id,
                        self._clock(),
                    ),
                )
        state = ControlState.ALREADY_ENDED if ended else ControlState.CANCELLED
        return {"subscription_id": str(subscription_id), **control_status(state)}

    async def deletion_target(
        self, caller: ContextCaller, *, context_id: ContextId
    ) -> WorkspaceDeletionTarget:
        """The workspace the deletion card names; refused before any card is asked."""

        async with self._coordinator.hold():
            await self._access.validate_preparation(
                caller, ContextHostOperation.DELETE, {"context_id": context_id}
            )
            require_personal_workspace(self._directory(), caller, context_id)
            state = await self._access.preparation_target(
                caller, context_id, FileAccess.READ_ONLY
            )
            if state.record.lifecycle is not ContextLifecycle.CLOSED:
                raise ContextAccessDenied(
                    "Close the workspace with close() and wait until its lifecycle "
                    "reads closed before deleting it"
                )
            return WorkspaceDeletionTarget(context_id=context_id, title=_title(state))

    async def delete(
        self, caller: ContextCaller, target: WorkspaceDeletionTarget
    ) -> JsonObject:
        """Delete the workspace the person approved on its card."""

        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.DELETE, {"context_id": target.context_id}
            )
            directory = self._directory()
            if directory.tombstone(target.context_id) is None:
                require_personal_workspace(directory, caller, target.context_id)
        deleted = await self._deletion().delete_closed(target.context_id)
        return {
            "context_id": target.context_id,
            "title": target.title,
            "deleted_context_ids": list(deleted),
        }


__all__ = [
    "ContextAgentWorkspaces",
    "WorkspaceDeletionPort",
    "WorkspaceDeletionTarget",
    "require_personal_workspace",
]
