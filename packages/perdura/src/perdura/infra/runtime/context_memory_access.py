"""Authorize memory against the same current Context actors and source grants."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.context import ContextLifecycle
from perdura.abi.context_resources import SharedContextResource
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFilesystemPort,
    MemoryFilesystemResource,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_memory_access import (
    MemoryCaller,
    NativeMemoryCaller,
    memory_caller_context,
)
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextRuntimeSnapshotPort,
)
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_shared_root,
)
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.execution.memory_filesystem import HostMemoryResource
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.kernel.context.operation_source import calling_code
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.resource_access import context_resource_access
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import configuration_digest
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.runtime_projection import with_run_security
from perdura.primitive.identities import ContextId


@dataclass
class _MemoryAuthority:
    policy: CurrentFilePolicy
    ownership: tuple[PermissionRequirement, ...]
    coordinator: ContextAdmissionCoordinator
    effect_access: FileAccess
    active: bool = True

    def authorize(
        self,
        requirement: PermissionRequirement,
        aliases: tuple[FilesystemPermissionObject, ...],
    ) -> None:
        if not self.active:
            raise PermissionError("Memory operation filesystem capability has ended")
        self.coordinator.require_held()
        if (
            self.effect_access is FileAccess.READ_ONLY
            and requirement.level is PermissionLevel.READ_WRITE
        ):
            raise ContextAccessDenied(
                "A memory read capability cannot mutate its filesystem"
            )
        decision = self.policy.resolve(
            (requirement,),
            ownership=self.ownership,
            refusal_aliases=((requirement, aliases),),
        )
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)


@dataclass(frozen=True)
class LocalContextMemoryAccess:
    contexts: ContextRuntimeSnapshotPort
    instance_state: Callable[[], InstanceState]
    configurations: ContextRuntimeQueries
    coordinator: ContextAdmissionCoordinator
    directories: ContextDirectories

    async def _caller(self, run: MemoryCaller) -> ContextState:
        context_id = memory_caller_context(run)
        state = await self.contexts.current(context_id)
        if state.record.permission_goal_epoch != run.permission_goal_epoch:
            raise ContextAccessDenied("Memory caller belongs to another goal")
        if isinstance(run, RunRecord):
            current = state.run(run.invocation.run_id)
            if (
                current.invocation != run.invocation
                or current.configuration != run.configuration
                or current.driver != run.driver
                or current.responsible_endpoint_id != run.responsible_endpoint_id
            ):
                raise ContextAccessDenied(
                    "Memory caller does not match its admitted Run"
                )
        else:
            if run.inference is not None:
                actual = state.code_runs.inference_admission(
                    run.inference.origin.operation_id
                )
                if (
                    actual is None
                    or actual.context_id != context_id
                    or actual.permission_goal_epoch != run.permission_goal_epoch
                    or actual.model_copy(
                        update={"lifecycle": None, "current_execution_skills": None}
                    )
                    != run.inference.model_copy(
                        update={"lifecycle": None, "current_execution_skills": None}
                    )
                    or configuration_digest(run.configuration)
                    != actual.configuration_ref.sha256
                ):
                    raise ContextAccessDenied(
                        "Memory caller does not match its admitted Inference"
                    )
            if run.operation_id is not None:
                operation = state.current_operations.get(run.operation_id)
                claim = None if operation is None else calling_code(state, operation)
                if claim is None or claim.claim_id != run.claim_id:
                    raise ContextAccessDenied(
                        "Memory caller does not match its CodeRun claim"
                    )
                submission = state.code_runs.submission(claim.code_run_id)
                record = state.code_runs.record(claim.code_run_id)
                origin = None if submission is None else submission.inference_origin
                expected = (
                    state.code_runs.inference_admission(origin.operation_id)
                    if origin is not None
                    else None
                    if record is None or record.run_id is None
                    else state.code_runs.admission_for_legacy_run(record.run_id)
                )
                if (None if expected is None else expected.origin) != (
                    None if run.inference is None else run.inference.origin
                ):
                    raise ContextAccessDenied(
                        "Memory caller has another originating Inference"
                    )
            elif run.inference is None:
                raise ContextAccessDenied("Memory caller has no admitted execution")
        await self.configurations.require_context_access_held(context_id)
        return state

    async def targets(self, run: MemoryCaller) -> tuple[ContextId, ...]:
        async with self.coordinator.hold():
            await self._caller(run)
            caller = memory_caller_context(run)
            personal = run.configuration.lineage[0].context_id
            root = run.configuration.workspace_id or personal
            targets = [root]
            if personal != root:
                targets.append(personal)
            for entry in self.instance_state().contexts.entries:
                target = entry.intent.context_id
                if (
                    target in targets
                    or target == caller
                    or entry.phase is not ContextProvisioningPhase.READY
                ):
                    continue
                # Sharing is the Context's current record: listing who
                # shares memory loads no other Context's history.
                try:
                    source = await self.contexts.current(target)
                except ContextRuntimeUnavailableError:
                    # An owner that cannot open shares no memory this Run
                    # could read; every other Context's Run goes on.
                    continue
                if (
                    context_resource_access(
                        source.record, caller, SharedContextResource.MEMORY
                    )
                    is not None
                ):
                    targets.append(target)
            return tuple(targets)

    async def authorize(
        self, run: MemoryCaller, target: ContextId, access: FileAccess
    ) -> ResolvedContext:
        if self.coordinator.held_by_current_task():
            return await self._authorize_held(run, target, access)
        async with self.coordinator.hold():
            return await self._authorize_held(run, target, access)

    @asynccontextmanager
    async def hold(
        self,
        run: MemoryCaller,
        target: ContextId,
        access: FileAccess,
        *,
        prepared: MemoryAccessTarget,
        resource: MemoryFilesystemResource,
    ) -> AsyncIterator[MemoryFilesystemPort]:
        if self.coordinator.held_by_current_task():
            async with self._hold_held(
                run, target, access, prepared, resource
            ) as configuration:
                yield configuration
            return
        async with self.coordinator.hold():
            async with self._hold_held(
                run, target, access, prepared, resource
            ) as configuration:
                yield configuration

    @asynccontextmanager
    async def _hold_held(
        self,
        run: MemoryCaller,
        target: ContextId,
        access: FileAccess,
        prepared: MemoryAccessTarget,
        resource: MemoryFilesystemResource,
    ) -> AsyncIterator[MemoryFilesystemPort]:
        await self._authorize_held(run, target, access)
        if resource.root != self.directories.memory(target):
            raise ContextAccessDenied("Memory resource placement changed")
        actual = await self._prepare_held(run, target, resource, access)
        if actual != prepared:
            raise ContextAccessDenied("Memory store source authority changed")
        caller = await self._caller(run)
        policy = await self.configurations.runtime_file_policy(caller)
        if isinstance(run, NativeMemoryCaller):
            policy = with_run_security(policy, run.security)
        authority = _MemoryAuthority(policy, actual.ownership, self.coordinator, access)
        try:
            authority.authorize(actual.requirement, actual.refusal_aliases)
            for requirement in actual.additional_requirements:
                authority.authorize(requirement, ())
            filesystem = resource.filesystem(authority)
            try:
                yield filesystem
                resource.require_current()
            finally:
                filesystem.close()
        finally:
            authority.active = False

    def bind_resource(self, target: ContextId, root: Path) -> MemoryFilesystemResource:
        if root != self.directories.memory(target):
            raise ContextAccessDenied("Memory resource has another construction root")
        bindings = [
            source_binding(
                LOCAL_INSTANCE_ID,
                Path("/"),
                FilesystemNamespace.HOST,
                None,
                resolve=Path.resolve,
            )
        ]
        owners = {
            target,
            *(
                entry.intent.context_id
                for entry in self.instance_state().contexts.entries
            ),
        }
        for owner in owners:
            roots = self.directories.roots(owner)
            bindings.append(
                source_binding(
                    LOCAL_INSTANCE_ID,
                    roots.workspace,
                    roots.workspace_namespace,
                    roots.workspace_owner_context_id,
                    logical_root="/workspace"
                    if roots.workspace_namespace is FilesystemNamespace.TASK
                    else None,
                    resolve=Path.resolve,
                )
            )
            shared = context_shared_root(self.directories.instance_root, owner)
            if shared.exists():
                bindings.append(
                    source_binding(
                        LOCAL_INSTANCE_ID,
                        shared,
                        FilesystemNamespace.TASK,
                        owner,
                        logical_root="/agent",
                        resolve=Path.resolve,
                    )
                )
        sources = FilesystemSourceRegistry(
            instance_id=LOCAL_INSTANCE_ID, bindings=tuple(bindings)
        )
        roots = self.directories.roots(target)
        placement = source_binding(
            LOCAL_INSTANCE_ID,
            roots.workspace,
            roots.workspace_namespace,
            roots.workspace_owner_context_id,
            logical_root="/workspace"
            if roots.workspace_namespace is FilesystemNamespace.TASK
            else None,
            resolve=Path.resolve,
        )
        memory_native = placement.native_root / root.relative_to(roots.workspace)
        return HostMemoryResource(
            root=root,
            owner=target,
            sources=sources,
            instance_root=self.directories.instance_root,
            ownership_object=sources.object_at(
                memory_native, extent=FilesystemObjectExtent.DIRECTORY
            ),
        )

    async def prepare(
        self,
        run: MemoryCaller,
        target: ContextId,
        resource: MemoryFilesystemResource,
        access: FileAccess,
    ) -> MemoryAccessTarget:
        if self.coordinator.held_by_current_task():
            return await self._prepare_held(run, target, resource, access)
        async with self.coordinator.hold():
            return await self._prepare_held(run, target, resource, access)

    async def _prepare_held(
        self,
        run: MemoryCaller,
        target: ContextId,
        resource: MemoryFilesystemResource,
        access: FileAccess,
    ) -> MemoryAccessTarget:
        await self._authorize_held(run, target, access)
        if resource.root != self.directories.memory(target):
            raise ContextAccessDenied("Memory runtime has another resource root")
        prepared = resource.prepare_access(access, run.permission_goal_epoch)
        filesystems = CurrentRunFilesystem(
            contexts=self.contexts,
            configurations=self.configurations,
            coordinator=self.coordinator,
            directories=self.directories,
        )
        projection = (
            await filesystems.authorized_projection_held(run)
            if isinstance(run, RunRecord)
            else await filesystems.authorized_context_projection_held(run.configuration)
        )
        return prepared.model_copy(
            update={
                "ownership": (
                    *prepared.ownership,
                    *projection.ownership(LOCAL_INSTANCE_ID, resolve=Path.resolve),
                )
            }
        )

    async def _authorize_held(
        self, run: MemoryCaller, target: ContextId, access: FileAccess
    ) -> ResolvedContext:
        caller = await self._caller(run)
        source = (
            caller
            if target == caller.record.context_id
            else await self.contexts.current(target)
        )
        if target != caller.record.context_id:
            await self.configurations.require_context_access_held(target)
        if access is FileAccess.READ_WRITE:
            if source.record.lifecycle is not ContextLifecycle.OPEN:
                raise ContextAccessDenied("A closed memory owner does not admit writes")
            if isinstance(run, NativeMemoryCaller):
                if run.operation_id is None:
                    raise ContextAccessDenied(
                        "Memory writes require a live CodeRun call"
                    )
            elif not caller.code_runs.running and caller.run(
                run.invocation.run_id
            ).phase not in {RunPhase.RUNNING, RunPhase.PAUSING}:
                raise ContextAccessDenied(
                    "Memory writes require the caller's running Run"
                )
        admitted = context_resource_access(
            source.record, caller.record.context_id, SharedContextResource.MEMORY
        )
        if target == run.configuration.workspace_id:
            admitted = FileAccess.READ_WRITE
        if (
            target == run.configuration.lineage[0].context_id
            and target != caller.record.context_id
            and admitted is None
        ):
            admitted = FileAccess.READ_ONLY
        if admitted is None or (
            access is FileAccess.READ_WRITE and admitted is not FileAccess.READ_WRITE
        ):
            raise ContextAccessDenied("The memory owner has not granted this access")
        if target == caller.record.context_id:
            return run.configuration
        return await self.configurations.configuration_for_held(source)
