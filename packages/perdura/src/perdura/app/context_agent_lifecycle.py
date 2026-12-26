"""An Agent closes or reopens a Context below its own; Personal reopens any workspace."""

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageSourceKind,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextLogAdvanceSubscription,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.reclaimed_workspace_reopening import ReclaimedWorkspaceSender
from perdura.app.workspace_restore import WorkspaceRestore, WorkspaceRestorePorts
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.identities import CommandId, ContextId, OccurredAt


def _reading(state: ContextNow) -> JsonObject:
    return {
        "context_id": state.record.context_id,
        "lifecycle": state.record.lifecycle.value,
        "revision": state.record.revision,
    }


def _layer(directory: ContextDirectory, context_id: ContextId) -> AgentRole | None:
    entry = directory.entry(context_id)
    return None if entry is None else entry.intent.layer


def _is_workspace(directory: ContextDirectory, context_id: ContextId) -> bool:
    return _layer(directory, context_id) is AgentRole.WORKSPACE


class ContextAgentLifecycle:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        directory: Callable[[], ContextDirectory],
        clock: Callable[[], OccurredAt],
        subscribe: Callable[[ContextId], ContextLogAdvanceSubscription],
    ) -> None:
        self._access = access
        self._coordinator = coordinator
        self._directory = directory
        self._clock = clock
        self._subscribe = subscribe

    async def close(
        self, caller: ContextCaller, *, context_id: ContextId
    ) -> JsonObject:
        """Request close on a strict descendant of the caller; do not wait.

        An Agent ends its own goal with return or RunFailed; Perdura reclaims a
        settled workspace. Closing itself, an ancestor, a sibling or an
        unrelated Context is refused before anything is read or committed.
        """

        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.CLOSE, {"context_id": context_id}
            )
            directory = self._directory()
            if directory.tombstone(context_id) is not None:
                raise ContextDeletedError(context_id)
            if context_id == caller.context_id:
                raise ContextAccessDenied(
                    "An Agent does not close its own Context: settle its "
                    "WorkItems with item.complete or item.cancel instead"
                )
            if context_id not in directory.descendant_context_ids(caller.context_id):
                raise ContextAccessDenied(
                    "Agent close requires a descendant of the caller's own Context"
                )
            observed = await self._access.target(
                caller, context_id, FileAccess.READ_ONLY
            )
            if observed.record.lifecycle is not ContextLifecycle.OPEN:
                return _reading(observed)
            await self._access.target(caller, context_id, FileAccess.READ_WRITE)
            command_id = CommandId(
                derive_intent_digest(
                    "context.agent.close", caller.model_dump_json(), str(context_id)
                )
            )
            request = RequestContextClose(
                context_id=context_id,
                expected_revision=observed.record.revision,
                message_id=derive_message_id(command_id, 0),
                occurred_at=self._clock(),
                source=EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT,
                    endpoint_id=context_endpoint_id(caller.context_id),
                ),
            )
            await self._access.submit_target(
                caller,
                context_id,
                Command(
                    command_id=command_id, name=REQUEST_CONTEXT_CLOSE, data=request
                ),
            )
            return _reading(
                await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            )

    def sender(self, caller: ContextCaller) -> ReclaimedWorkspaceSender:
        """An Agent's authority in the one delivery entry to a workspace."""

        return _AgentWorkspaceSender(
            access=self._access,
            coordinator=self._coordinator,
            directory=self._directory,
            clock=self._clock,
            subscribe=self._subscribe,
            caller=caller,
        )

    async def reopen(
        self, caller: ContextCaller, *, context_id: ContextId
    ) -> JsonObject:
        """Restore a closed Context below the caller, or any workspace for Personal."""

        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.REOPEN, {"context_id": context_id}
            )
            directory = self._directory()
            if directory.tombstone(context_id) is not None:
                raise ContextDeletedError(context_id)
            personal_workspace = _layer(
                directory, caller.context_id
            ) is AgentRole.PERSONAL and _is_workspace(directory, context_id)
            if not personal_workspace and context_id not in (
                directory.descendant_context_ids(caller.context_id)
            ):
                raise ContextAccessDenied(
                    "Agent reopen requires a Context below the caller's own "
                    "or a workspace of the Personal Agent"
                )
            observed, _ = await self._access.lifecycle_target(
                caller, context_id, context_id
            )
            command_id = CommandId(
                derive_intent_digest(
                    "context.agent.reopen", caller.model_dump_json(), str(context_id)
                )
            )
            ports = _AgentRestorePorts(self._access, caller, context_id)
            if (
                observed.record.lifecycle is ContextLifecycle.OPEN
                and await ports.receipt(context_id, command_id) is None
            ):
                return _reading(observed)
            restored = await WorkspaceRestore(
                ports,
                source=EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT,
                    endpoint_id=context_endpoint_id(caller.context_id),
                ),
                clock=self._clock,
            ).restore_held(directory, context_id, observed.record.revision, command_id)
            return _reading(restored)


class _AgentRestorePorts:
    def __init__(
        self,
        access: ContextExecutionAccess,
        caller: ContextCaller,
        workspace_id: ContextId,
        *,
        preparation: bool = False,
    ) -> None:
        self._access = access
        self._caller = caller
        self._workspace_id = workspace_id
        self._preparation = preparation

    async def now(self, context_id: ContextId) -> ContextNow:
        state, _ = await self._access.lifecycle_target(
            self._caller, self._workspace_id, context_id, preparation=self._preparation
        )
        return state

    async def receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self._access.read_lifecycle_command_receipt(
            self._caller,
            self._workspace_id,
            context_id,
            command_id,
            preparation=self._preparation,
        )

    async def lineage(self, state: ContextNow) -> ContextLineage:
        _, lineage = await self._access.lifecycle_target(
            self._caller,
            self._workspace_id,
            state.record.context_id,
            preparation=self._preparation,
        )
        return lineage

    async def submit(self, context_id: ContextId, command: Command) -> None:
        await self._access.submit_reopen(
            self._caller,
            self._workspace_id,
            context_id,
            command,
            preparation=self._preparation,
        )


class _AgentWorkspaceSender:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        directory: Callable[[], ContextDirectory],
        clock: Callable[[], OccurredAt],
        subscribe: Callable[[ContextId], ContextLogAdvanceSubscription],
        caller: ContextCaller,
    ) -> None:
        self._access = access
        self._coordinator = coordinator
        self._directory = directory
        self._clock = clock
        self._subscribe = subscribe
        self._caller = caller

    async def directory_held(self) -> ContextDirectory:
        self._coordinator.require_held()
        return self._directory()

    def may_restore(self, directory: ContextDirectory, workspace_id: ContextId) -> bool:
        # Only an Agent above the workspace reopens it by its message.
        return workspace_id != self._caller.context_id and (
            workspace_id in directory.descendant_context_ids(self._caller.context_id)
        )

    def restore_ports(self, workspace_id: ContextId) -> WorkspaceRestorePorts:
        # A message restores before its effect barrier as well as during it.
        return _AgentRestorePorts(
            self._access, self._caller, workspace_id, preparation=True
        )

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self._subscribe(context_id)

    def command_time(self) -> OccurredAt:
        return self._clock()
