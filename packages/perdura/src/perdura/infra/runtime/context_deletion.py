"""Host adapter for deleting a closed Context subtree."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol

from anyio import to_thread
from perdura.abi.notice.message import Message
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_actor_access import (
    ContextRuntimeUnavailableError,
    ready_context_entry,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.persistence.context.deletion_backup import (
    backup_damaged_workspace,
    selected_damaged_workspace_backup,
)
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.instance.store_layout import (
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    store_resources_root,
)
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.primitive.identities import CommandId, ContextId, MessageId, OccurredAt


class ContextExecutionStop(Protocol):
    async def stop(self, context_id: ContextId) -> None: ...
    async def quiesce(self, context_id: ContextId) -> None: ...


class LocalContextDeletion:
    def __init__(
        self,
        *,
        instance: InstanceLifecycle,
        contexts: ContextSupervisor,
        execution: ContextExecutionStop,
        coordinator: ContextAdmissionCoordinator,
        instance_root: Path,
        environments: TaskEnvironmentRegistry,
    ) -> None:
        self._instance = instance
        self._contexts = contexts
        self._execution = execution
        self._coordinator = coordinator
        self._instance_root = instance_root
        self._environments = environments

    def authorize_operator_call(self, call: BoundaryCallContext) -> None:
        LocalOperatorContextReads.authorize_operator_call(call)

    def hold(self) -> AbstractAsyncContextManager[None]:
        return self._coordinator.hold()

    def directory(self) -> ContextDirectory:
        return self._instance.state.contexts

    async def snapshot(self, context_id: ContextId) -> ContextNow:
        """What a Context that works is; one that cannot serve is refused."""

        self._contexts.require_available(context_id)
        return await self._contexts.now(context_id)

    async def require_owner(self, context_id: ContextId) -> None:
        entry = ready_context_entry(self.directory(), context_id)
        await self._contexts.ensure_context(entry)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._contexts.read(context_id, question)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await self._instance.submit_instance(command)

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self._instance.read_instance_command_receipt(command_id)

    async def read_instance_message(self, message_id: MessageId) -> Message | None:
        return await self._instance.read_instance_message(message_id)

    async def retire(self, context_id: ContextId) -> None:
        await self._execution.stop(context_id)
        await self._contexts.retire(context_id)

    async def quiesce(self, context_id: ContextId) -> None:
        try:
            await self._execution.quiesce(context_id)
        except RuntimeError as error:
            raise ContextRuntimeUnavailableError(context_id) from error
        await self._contexts.quiesce(context_id)

    async def backup(self, subtree: tuple[ContextId, ...]) -> None:
        try:
            await to_thread.run_sync(
                backup_damaged_workspace,
                self._instance_root,
                subtree,
                self._instance.root_lease.require,
            )
        except OSError as error:
            raise ValueError(
                "The complete private backup could not be read, written or verified; source state was retained"
            ) from error

    async def backup_location(self, subtree: tuple[ContextId, ...]) -> str:
        self._instance.root_lease.require()
        try:
            location = await to_thread.run_sync(
                selected_damaged_workspace_backup,
                self._instance_root,
                subtree,
                self._instance.root_lease.require,
            )
        except OSError as error:
            raise ValueError(
                "The selected retained backup could not be read"
            ) from error
        return str(location)

    async def remove_store(self, context_id: ContextId) -> None:
        await self._environments.reclaim(
            context_environment_root(self._instance_root, context_id)
        )
        await to_thread.run_sync(
            remove_context_store,
            context_store_root(self._instance_root, context_id),
            context_store_path(self._instance_root, context_id),
            self._instance.root_lease.require,
        )

    def command_time(self) -> OccurredAt:
        return self._instance.command_time()


def remove_context_store(
    root: Path, store: Path, require_storage: Callable[[], None]
) -> None:
    """Remove one Context root while keeping a surviving log readable.

    An interrupted deletion leaves either the log with its content-addressed
    bytes or a root whose log has already been removed. The next Host can
    validate and finish deleting either partial root.
    """

    require_storage()
    if not root.exists():
        return
    resources = store_resources_root(root)
    retained_until_log_removal = frozenset(
        {
            store.name,
            *(f"{store.name}{suffix}" for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES),
            resources.name,
        }
    )
    for child in sorted(root.iterdir()):
        if child.name in retained_until_log_removal:
            continue
        require_storage()
        _remove(child)
    for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES:
        require_storage()
        _remove(store.with_name(f"{store.name}{suffix}"))
    require_storage()
    _remove(store)
    require_storage()
    _remove(resources)
    require_storage()
    root.rmdir()


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, onexc=_make_writable_and_retry)


def _make_writable_and_retry(
    function: Callable[[str], object], path: str, error: BaseException
) -> None:
    if isinstance(error, FileNotFoundError):
        return
    parent = os.path.dirname(path)
    os.chmod(
        parent, stat.S_IMODE(os.lstat(parent).st_mode) | stat.S_IWUSR | stat.S_IXUSR
    )
    if not os.path.islink(path) and os.path.isdir(path):
        os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | stat.S_IRWXU)
    function(path)


__all__ = ["LocalContextDeletion", "remove_context_store"]
