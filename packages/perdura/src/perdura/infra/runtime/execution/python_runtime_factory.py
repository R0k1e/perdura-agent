"""Runtime factory for Job-owned PythonRuntimeActor children."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.workdir import runtime_media_presentations_root
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_artifacts_root,
    context_runtime_cache_key,
    context_shared_root,
)
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentProvision
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.retained_directory import reconcile_retained_children
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.execution.committed_step_executor import (
    LiveStepExecution,
    build_committed_step_executor,
)
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationFailureObserver,
    NamespaceGenerationStore,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.execution.step_namespace_generations import (
    PublishedStepNamespaceGenerations,
    StepNamespaceGenerations,
    StepNamespaceResidency,
    WithdrawnStepNamespaceGenerations,
)
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import ContextId, OccurredAt


class RunEnvironmentProvisioner(Protocol):
    async def __call__(
        self,
        *,
        environment_root: Path,
        shared_dir: Path,
        context_id: ContextId,
    ) -> TaskEnvironmentProvision: ...


class RunArtifactProvisioner(Protocol):
    async def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        workdir: Path,
    ) -> None: ...


class LiveStepExecutionFactory(Protocol):
    """Build one volatile execution runtime with exact Job filesystem scope."""

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> LiveStepExecution: ...


class PythonRuntimeFactory:
    """Compose live execution, namespace generation store, and one PythonRuntimeActor."""

    def __init__(
        self,
        *,
        instance_root: Path,
        live_step_execution_factory: LiveStepExecutionFactory,
        environment_provisioner: RunEnvironmentProvisioner,
        artifact_provisioner: RunArtifactProvisioner,
        context_runtime_cache: CacheArea,
        generation_observer: NamespaceGenerationFailureObserver,
        mailbox_capacity: int,
        clock: Callable[[], OccurredAt],
        namespace_residency: StepNamespaceResidency = (
            StepNamespaceResidency.PERSISTENT
        ),
    ) -> None:
        if mailbox_capacity < 1:
            raise ValueError(
                "PythonRuntimeFactory: mailbox_capacity must be positive; "
                f"mailbox_capacity={mailbox_capacity!r}"
            )
        self._instance_root = instance_root.resolve()
        self._live_step_execution_factory = live_step_execution_factory
        self._environment_provisioner = environment_provisioner
        self._artifact_provisioner = artifact_provisioner
        self._context_runtime_cache = context_runtime_cache
        self._generation_observer = generation_observer
        self._mailbox_capacity = mailbox_capacity
        self._clock = clock
        self._namespace_residency = namespace_residency

    @asynccontextmanager
    async def __call__(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> AsyncIterator[PythonRuntimeActor]:
        self._context_runtime_cache.require_available()
        context_id = activation.run.invocation.context_id
        run_id = activation.run.invocation.run_id
        generation_store = FilesystemNamespaceGenerationStore(self._instance_root)
        if (filesystem.context_id, filesystem.run_id) != (context_id, run_id):
            raise ValueError("Runtime filesystem belongs to another Context or Run")
        workdir = filesystem.workdir
        environment_root = context_environment_root(self._instance_root, context_id)
        shared_dir = context_shared_root(self._instance_root, context_id)
        for directory in (workdir, filesystem.reference_inputs_root, shared_dir):
            make_directories(directory)
        with self._context_runtime_cache.hold(
            context_runtime_cache_key(context_id),
            build=_empty_entry,
            verify=Path.is_dir,
        ):
            generation_store.remove_orphans(
                context_id, activation.owned_generation_references
            )
            provision = await self._environment_provisioner(
                environment_root=environment_root,
                shared_dir=shared_dir,
                context_id=context_id,
            )
            self._context_runtime_cache.require_available()
            self._reconcile_runtime_artifacts(self._instance_root, activation)
            async with self._actor(
                activation=activation,
                filesystem=filesystem,
                generation_store=generation_store,
                environment_replaced=(provision is TaskEnvironmentProvision.REPLACED),
            ) as actor:
                yield actor

    @asynccontextmanager
    async def _actor(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
        generation_store: NamespaceGenerationStore,
        environment_replaced: bool,
    ) -> AsyncIterator[PythonRuntimeActor]:
        context_id = activation.run.invocation.context_id
        run_id = activation.run.invocation.run_id
        workdir = filesystem.workdir
        await self._artifact_provisioner(
            instance_root=self._instance_root,
            activation=activation,
            workdir=workdir,
        )
        runtime = self._live_step_execution_factory(
            instance_root=self._instance_root,
            activation=activation,
            filesystem=filesystem,
        )
        executor = build_committed_step_executor(
            context_id=context_id,
            run_id=run_id,
            attempt=activation.attempt,
            runtime=runtime,
            generations=self._namespace_generations(
                activation,
                generation_store,
                environment_replaced=environment_replaced,
            ),
        )
        async with PythonRuntimeActor.running(
            executor=executor,
            mailbox_capacity=self._mailbox_capacity,
            clock=self._clock,
        ) as actor:
            yield actor

    def _namespace_generations(
        self,
        activation: RunActivation,
        generation_store: NamespaceGenerationStore,
        *,
        environment_replaced: bool,
    ) -> StepNamespaceGenerations:
        """Select which of the two generation lifecycles this run holds."""

        if self._namespace_residency is StepNamespaceResidency.FRESH_PER_STEP:
            return WithdrawnStepNamespaceGenerations()
        return PublishedStepNamespaceGenerations(
            context_id=activation.run.invocation.context_id,
            run_id=activation.run.invocation.run_id,
            generation_store=generation_store,
            generation_observer=self._generation_observer,
            recovery_generations=activation.recovery_generations,
            environment_replaced=environment_replaced,
        )

    @staticmethod
    def _reconcile_runtime_artifacts(
        instance_root: Path,
        activation: RunActivation,
    ) -> None:
        """Reclaim the three unbounded `runtime/` subtrees at Task activation.

        Beside `generation_store.remove_orphans` above -- the same
        "reconcile once at Task activation" hook -- for the Task-private
        runtime artifact root's own unbounded directories: leftover nested
        boot artifacts and the two media directories `file.show` and Codex
        media presentation write into but never prune.
        """

        runtime_artifacts_root = context_runtime_artifacts_root(
            instance_root, activation.run.invocation.context_id
        )
        retained_boot_identities = frozenset({str(activation.run.invocation.run_id)})
        reconcile_retained_children(
            runtime_artifacts_root / "boots", retained_boot_identities
        )
        reconcile_retained_children(
            context_media_inputs_root(
                instance_root, activation.run.invocation.context_id
            ),
            activation.referenced_media_digests,
            # A live Shell may still hold this compiled source across activation.
            # Prune its unreferenced children without replacing the source inode.
            keep_root_when_empty=True,
        )
        reconcile_retained_children(
            runtime_media_presentations_root(runtime_artifacts_root),
            activation.referenced_media_digests,
        )


def _empty_entry(target: Path) -> None:
    target.mkdir()


__all__ = [
    "LiveStepExecutionFactory",
    "PythonRuntimeFactory",
    "RunArtifactProvisioner",
    "RunEnvironmentProvisioner",
]
