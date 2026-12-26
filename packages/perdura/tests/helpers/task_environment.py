"""Provision one Task environment in a test, through the registry that owns it.

Production resolves a runtime root to its one manager through
``TaskEnvironmentRegistry`` held by the composition root. A test that only
needs an environment on disk has no composition root to ask, so it builds a
registry of its own here. The metadata-only ownership fixture below instead
uses one real empty-venv manager with an existing interpreter; it proves no
sealed-runtime import or dependency-installation contract.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import (
    AbstractAsyncContextManager,
    ExitStack,
    asynccontextmanager,
    nullcontext,
)
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MethodType
from unittest.mock import MagicMock

from perdura.abi.execution.context import FilesystemCreationPort, FilesystemTargetPort
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import PythonEnvironmentPermissionObject
from perdura.infra.process.managed_process import ProcessOutput
from perdura.infra.runtime.execution.live_step_context import (
    CurrentFilePolicyResolver,
    LiveStepKernelContext,
)
from perdura.infra.runtime.execution.task_environment import (
    EnvironmentChange,
    TaskEnvironmentCommandRunner,
    TaskEnvironmentManager,
    production_task_environment_seed,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    FilesystemBindIntent,
    HeldDirectoryAnchor,
    HostFilesystemResources,
    walk_anchored,
)
from perdura.infra.runtime.sandbox.process_launch import find_venv_python
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.primitive.identities import ContextId, InstanceId

from helpers.verified_routes import bind_filesystem_admission


class _MoveAside:
    """Discard a replaced venv by one rename beside it, as the Host would."""

    def discard(self, tree: Path) -> None:
        tree.rename(tree.with_name(f"{tree.name}.discarded-{uuid.uuid4().hex}"))


async def ensure_task_environment(
    *,
    runtime_root: Path,
    shared_dir: Path,
    shared_cache: SharedTaskEnvironmentCache,
    runner: TaskEnvironmentCommandRunner,
    context_id: ContextId,
) -> TaskEnvironmentRegistry:
    """Provision the environment and return the registry that provisioned it."""

    registry = TaskEnvironmentRegistry(
        seed=production_task_environment_seed(runner),
        runner=runner,
        shared_cache=shared_cache,
        discard=_MoveAside(),
    )
    await registry.ensure(
        runtime_root=runtime_root, shared_dir=shared_dir, context_id=context_id
    )
    return registry


__all__ = [
    "ManagedEnvironmentOwner",
    "empty_managed_environment",
    "ensure_task_environment",
    "host_file_service_context",
]


class _ExistingInterpreter:
    """Use already installed Python for an empty-venv ownership protocol fixture."""

    def __init__(self, uv_cache: Path):
        self.uv_cache = uv_cache

    def hold_build_inputs(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def entry(self) -> Path:
        return Path(sys.executable).resolve().parent.parent


class _HomeBoundRunner:
    def __init__(self, runner: TaskEnvironmentCommandRunner, home: Path):
        self.runner = runner
        self.home = home

    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None,
        timeout: float | None,
    ) -> ProcessOutput:
        return await self.runner.run(
            command, env={**(env or {}), "HOME": str(self.home)}, timeout=timeout
        )


@dataclass(frozen=True)
class ManagedEnvironmentOwner:
    """One actual manager's construction receipt, not a seeded runtime proof."""

    root: Path
    manager: TaskEnvironmentManager

    def interpreter(self) -> Path:
        """Resolve the venv interpreter the way the package port does."""
        interpreter = find_venv_python(self.root)
        if interpreter is None:
            raise RuntimeError("The fixture environment is not provisioned")
        return interpreter

    def require_identity(
        self, *, instance_id: InstanceId, context_id: ContextId, environment_root: Path
    ) -> PythonEnvironmentPermissionObject:
        if environment_root != self.root:
            raise PermissionError("The fixture owns another environment")
        return self.manager.require_birth(context_id).permission_object(instance_id)

    @asynccontextmanager
    async def lease(
        self,
        *,
        environment_root: Path,
        expected: PythonEnvironmentPermissionObject,
        changes: bool = False,
    ) -> AsyncIterator[EnvironmentChange]:
        if environment_root != self.root:
            raise PermissionError("The fixture owns another environment")
        async with self.manager.lease(
            context_id=expected.context_id,
            expected_birth=expected.environment_identity,
            changes=changes,
        ) as change:
            yield change


async def empty_managed_environment(
    *, root: Path, context_id: ContextId, runner: TaskEnvironmentCommandRunner
) -> ManagedEnvironmentOwner:
    """Create an actual empty venv; never install packages or build a runtime."""
    root = root.resolve()
    home = root.parent / f"{root.name}-host-home"
    home.mkdir(parents=True, exist_ok=True)
    manager = TaskEnvironmentManager(
        root,
        runtime=_ExistingInterpreter(root.parent / f"{root.name}-uv-cache"),
        runner=_HomeBoundRunner(runner, home),
        discard=_MoveAside(),
    )
    await manager.ensure(
        context_id=context_id, shared_dir=root.parent / f"{root.name}-shared"
    )
    return ManagedEnvironmentOwner(root=root, manager=manager)


@dataclass(frozen=True)
class HostFileServiceFixture:
    resource: HostFilesystemResources
    release: ExitStack

    def prepare_target(self, path: str) -> FilesystemTargetPort:
        return self.resource.prepare_target(path)

    def close(self) -> None:
        self.release.close()


def host_file_service_context(
    context: MagicMock,
    policies: CurrentFilePolicyResolver,
    *,
    projection: ContextFilesystemProjection | None = None,
) -> HostFileServiceFixture:
    """Use Host descriptors and the fixture's actually constructed runtime source."""
    release = ExitStack()
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        root = HeldDirectoryAnchor(descriptor, host_root=True)
    finally:
        os.close(descriptor)
    release.callback(root.close)
    route = walk_anchored(root, str(context.runtime_root))
    with route.borrow_descriptor() as descriptor:
        runtime = HeldDirectoryAnchor(descriptor, route=route)
    release.callback(runtime.close)
    origin = FilesystemBindIntent(
        PurePosixPath(str(context.runtime_root)),
        FilesystemIdentity(
            instance_id=context.instance_id,
            namespace=FilesystemNamespace.TASK,
            owner_context_id=context.context_id,
            path="/runtime",
        ),
        runtime,
    )
    origins = [origin]
    if projection is not None:
        for binding in projection.source_bindings(
            context.instance_id, resolve=Path.resolve
        ):
            route = walk_anchored(root, str(binding.native_root))
            with route.borrow_descriptor() as descriptor:
                anchor = HeldDirectoryAnchor(descriptor, route=route)
            release.callback(anchor.close)
            origins.append(
                FilesystemBindIntent(
                    PurePosixPath(str(binding.native_root)), binding.identity, anchor
                )
            )
    resources = HostFilesystemResources(
        None, instance_id=context.instance_id, origin_intents=tuple(origins)
    )
    release.callback(resources.close)
    context.file_policy_resolver = policies
    bind_filesystem_admission(context)

    async def prepare(
        path: str,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort:
        return resources.prepare_target(
            path,
            extent,
            is_write=required_access is FileAccess.READ_WRITE,
            follow_final_symlink=follow_final_symlink,
        )

    async def create(
        path: str, *, required_access: FileAccess = FileAccess.READ_WRITE
    ) -> FilesystemCreationPort:
        return resources.prepare_creation(
            path, is_write=required_access is FileAccess.READ_WRITE
        )

    context.prepare_file_service_target = prepare
    context.prepare_file_service_creation = create
    context.prepare_task_environment = MethodType(
        LiveStepKernelContext.prepare_task_environment, context
    )
    return HostFileServiceFixture(resources, release)
