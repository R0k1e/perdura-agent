"""Bind Agent projections to one admitted Run's exact runtime and filesystem."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary, SandboxMode
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContribution,
    AgentDataPlaneFilesystem,
    SectionPlacement,
)
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.abi.plugin.data_plane import HOST_DATA_PLANE_OWNER
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import MessageGuideOwnerExclusion
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.runtime.execution.data_plane_resolution import (
    host_data_plane_declarations,
    resolve_data_plane_content,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.production_factories import (
    ContextAgentProjectionResolver,
)
from perdura.infra.runtime.run_opening_facts import FilesystemRunOpeningFacts
from perdura.infra.runtime.sandbox.boundary_notice import agent_boundary_notice
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import (
    build_agent_data_plane,
    build_dashboard_work_items,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
    DashboardSkillAssembly,
)
from perdura.kernel.memory.message_recall import recall_visible_messages_memory
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId


@dataclass(frozen=True)
class AgentProjectionResolverFactory:
    configurations: ContextRuntimeQueries
    capabilities: RunBoundCapabilities
    memory: MemoryRuntimes
    core_guides: Callable[[ContextId], MessageGuideContributionRegistry]
    guide_owner_exclusion_factory: Callable[
        [PluginRegistry, MessageGuideContributionRegistry], MessageGuideOwnerExclusion
    ]
    step_compute_seconds: float
    process_boundary: ResolvedProcessBoundary

    def opening_facts(self) -> FilesystemRunOpeningFacts:
        return FilesystemRunOpeningFacts(capabilities=self.capabilities)

    def __call__(self, *, run: RunRecord) -> ContextAgentProjectionResolver:
        registry = self.configurations.runtime_for(run.configuration).registry
        guides = MessageGuideContributionRegistry()
        for source in (
            self.core_guides(run.invocation.context_id),
            registry.message_guide_registry,
        ):
            for registered in source.registrations():
                guides.register(registered.contribution, owner=registered.owner)
        exclusion = self.guide_owner_exclusion_factory(registry, guides)

        def snapshot(state: ContextState, step: StepProjection):
            current = state.run(step.run_id)
            return registry.build_context_tool_docs_snapshot(current.configuration)

        async def data_plane(
            state: ContextState,
            step: StepProjection,
            filesystem: ContextFilesystemProjection,
            settings: ExecutionSettings,
        ) -> tuple[AgentDataPlane, DashboardAssemblyFacts]:
            current = state.run(step.run_id)
            await self.memory.binding(current)
            skills = self.capabilities.active_skills(run=current)
            content = await resolve_data_plane_content(
                (
                    *host_data_plane_declarations(self.memory),
                    *registry.list_data_plane_surface_declarations(),
                ),
                context_shared_root=filesystem.shared_root,
                run_workdir_root=filesystem.workdir,
                context_id=state.record.context_id,
                run_id=step.run_id,
            )
            plane = build_agent_data_plane(
                state=state,
                run=current,
                reference_inputs=step.reference_inputs,
                skills=skills,
                contributions=(
                    AgentDataPlaneContribution(
                        kind="execution_boundary",
                        title="Execution Boundary",
                        owner=HOST_DATA_PLANE_OWNER,
                        body=agent_boundary_notice(
                            resolve_boundary_for_mode(
                                self.process_boundary,
                                current.configuration.settings.sandbox
                                or SandboxMode.WORKSPACE_WRITE,
                            )
                        ),
                        source="host-runtime",
                        scope="run",
                        placement=SectionPlacement.DEFINITION,
                    ),
                    *content.contributions,
                ),
                filesystem=AgentDataPlaneFilesystem(
                    workdir=str(filesystem.workdir),
                    shared=str(filesystem.shared_root),
                    user_root=str(filesystem.user_root),
                ),
                settings=settings,
            )
            assembly = DashboardAssemblyFacts(
                work_items=build_dashboard_work_items(
                    state.work,
                    user_timezone=settings.user_timezone,
                    operations=state.operations,
                ),
                skills=tuple(
                    DashboardSkillAssembly(plugin_name=pin.plugin_name, skill=skill)
                    for pin, skill in zip(current.execution_skills, skills, strict=True)
                ),
                instruction_files=content.instruction_files,
                code_history=state.conversation.code_history,
            )
            return plane, assembly

        async def recall(
            state: ContextState,
            step: StepProjection,
            messages: tuple[AgentVisibleMessage, ...],
        ) -> tuple[AgentVisibleMessage, ...]:
            current = state.run(step.run_id)
            memory = await self.memory.binding(current)
            if memory is None:
                return messages
            return await recall_visible_messages_memory(
                messages,
                runtimes=memory.runtimes,
                policy=memory.recall_policy,
                now=datetime.fromtimestamp(step.started_at, UTC),
                task_description=current.driver.description
                if int(step.seq) == 0
                else "",
                at_task_start=int(step.seq) == 0,
            )

        return ContextAgentProjectionResolver(
            run=run,
            handle_classes=registry.handle_classes,
            tool_docs_snapshot_resolver=snapshot,
            data_plane_resolver=data_plane,
            message_memory_recall_resolver=recall,
            guide_registry=guides,
            excluded_guide_owners_resolver=lambda state, step: exclusion(
                configuration=state.run(step.run_id).configuration
            ),
            step_compute_seconds=self.step_compute_seconds,
        )
