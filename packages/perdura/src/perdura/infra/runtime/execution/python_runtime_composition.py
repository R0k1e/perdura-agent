"""Compose one native Run residency from required production capabilities."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.app.ablation_surfaces import step_namespace_residency
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.context_actor_access import ContextActorAccess
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.context.layout import (
    context_filesystem_roots,
    context_runtime_state_root,
)
from perdura.infra.runtime.execution.fresh_per_step_execution import (
    FreshPerStepLiveExecutionFactory,
)
from perdura.infra.runtime.execution.python_runtime_factory import PythonRuntimeFactory
from perdura.infra.runtime.execution.recorded_runtime_factory import (
    RecordedLiveStepExecutionFactory,
    SandboxSyscallExecutorFactory,
    StepInputProviderFactory,
)
from perdura.infra.runtime.execution.sandbox_launch import (
    LiveSandboxStepProcessFactory,
    SandboxLaunchConfigFactory,
)
from perdura.infra.runtime.execution.step_runtime_preparation import (
    StepRuntimePreparationResolverFactory,
)
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentProvision
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationFailureObserver,
)
from perdura.kernel.execution.step_namespace_generations import StepNamespaceResidency
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, OccurredAt


class RunEnvironmentRegistry(Protocol):
    async def ensure(
        self, *, runtime_root: Path, shared_dir: Path, context_id: ContextId
    ) -> TaskEnvironmentProvision: ...


class RunArtifactMaterializer(Protocol):
    async def __call__(
        self, *, run: RunRecord, roots: ContextFilesystemRoots, marker_root: Path
    ) -> object: ...


class RunMemoryPreparation(Protocol):
    def shown_root_index_grants(
        self, run: RunRecord
    ) -> tuple[tuple[str, str], ...]: ...


@dataclass(frozen=True)
class ProductionPythonRuntimeFactoryBuilder:
    goal_grants: GoalApprovalGrants
    instance_root: Path
    access: ContextActorAccess
    configurations: ContextRuntimeQueries
    bootstrap: FinalBootstrapConfig
    input_provider_factory: StepInputProviderFactory
    syscall_executor_factory: SandboxSyscallExecutorFactory
    sandbox_launch_config_factory: SandboxLaunchConfigFactory
    environment_registry: RunEnvironmentRegistry
    context_runtime_cache: CacheArea
    artifacts: RunArtifactMaterializer
    memory: RunMemoryPreparation
    generation_observer: NamespaceGenerationFailureObserver
    mailbox_capacity: int
    clock: Callable[[], OccurredAt]
    decision_completion_is_streaming: Callable[[CommittedStepExecution], bool]

    def __call__(self) -> PythonRuntimeFactory:
        execution = self.bootstrap.runtime.step_execution
        ablation = self.bootstrap.runtime.ablation

        async def provision(
            *, environment_root: Path, shared_dir: Path, context_id: ContextId
        ) -> TaskEnvironmentProvision:
            return await self.environment_registry.ensure(
                runtime_root=environment_root,
                shared_dir=shared_dir,
                context_id=context_id,
            )

        async def artifacts(
            *, instance_root: Path, activation: RunActivation, workdir: Path
        ) -> None:
            context_id = activation.run.invocation.context_id
            await self.artifacts(
                run=activation.run,
                roots=context_filesystem_roots(instance_root, context_id).model_copy(
                    update={"workspace": workdir}
                ),
                marker_root=context_runtime_state_root(instance_root, context_id),
            )

        live = RecordedLiveStepExecutionFactory(
            goal_grants=self.goal_grants,
            settlement_timeout_seconds=execution.step_settlement_timeout_seconds,
            access=self.access,
            configurations=self.configurations,
            input_provider_factory=self.input_provider_factory,
            process_factory=LiveSandboxStepProcessFactory(
                self.sandbox_launch_config_factory
            ),
            syscall_executor_factory=self.syscall_executor_factory,
            clock=self.clock,
            step_runtime_preparation_factory=StepRuntimePreparationResolverFactory(
                access=self.access,
                shown_root_index_grants=self.memory.shown_root_index_grants,
                commitment_authority=ablation.commitment_authority,
                past_is_retrievable=ablation.past_is_retrievable,
            ),
            decision_operation_timeout_seconds=execution.decision_phase_timeout_seconds,
            compute_operation_timeout_seconds=execution.runtime_operation_timeout_seconds,
            compute_stop_grace_seconds=execution.compute_stop_grace_seconds,
            decision_completion_is_streaming=self.decision_completion_is_streaming,
        )
        residency = step_namespace_residency(ablation)
        return PythonRuntimeFactory(
            instance_root=self.instance_root,
            namespace_residency=residency,
            live_step_execution_factory=live
            if residency is StepNamespaceResidency.PERSISTENT
            else FreshPerStepLiveExecutionFactory(live),
            environment_provisioner=provision,
            artifact_provisioner=artifacts,
            context_runtime_cache=self.context_runtime_cache,
            generation_observer=self.generation_observer,
            mailbox_capacity=self.mailbox_capacity,
            clock=self.clock,
        )
