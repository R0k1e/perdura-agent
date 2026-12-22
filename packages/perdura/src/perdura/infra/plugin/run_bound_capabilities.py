"""Plugin capabilities from the exact canonical package and runtime view."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from anyio import to_thread
from perdura.abi.notice.agent_context import AgentDataPlaneSkill
from perdura.abi.plugin.filesystem import ArtifactCopyResult, ArtifactCopyScope
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    PluginInstanceKey,
)
from perdura.abi.plugin.runtime_settings import (
    CodexAppPackageServer,
    EffectiveMcpServer,
    McpPackageServer,
    PackageMcpServer,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    ResolvedPluginPackage,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.package_archive import read_plugin_package_contents
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.capability_listing import (
    CAPABILITY_LIST_LIMIT,
    BoundMcpServer,
    BoundSkill,
    RunBoundCapabilityListing,
)
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, PluginName


@dataclass(frozen=True)
class RunBoundCapabilities:
    use_cases: PluginUseCases
    runtime: PluginCatalogRuntime
    configurations: ContextRuntimeQueries
    secret_backend: SecretOperationPort
    plugin_data_root: Callable[[ContextId, PluginName], Path]

    async def __call__(self, *, run: RunRecord) -> RunBoundCapabilityListing:
        await self.configurations.plugin_configuration(
            run.invocation.context_id, run.invocation.run_id
        )
        active = frozenset(pin.name for pin in run.execution_skills)
        skills = tuple(
            BoundSkill(
                name=item.declaration.name, description=item.declaration.description
            )
            for item in self.use_cases.effective_skills(
                self.runtime, configuration=run.configuration
            )
            if item.declaration.name not in active
        )
        registry = self.configurations.runtime_for(run.configuration).registry
        tool_mcp = PluginName("tool-mcp")
        servers: tuple[EffectiveMcpServer, ...] = ()
        if any(
            item.name == tool_mcp and item.binding is not None
            for item in run.configuration.plugins
        ):
            servers = registry.read_mcp_effective_servers(
                project_context_runtime_config(
                    tool_mcp,
                    configuration=run.configuration,
                    registry=registry,
                    secret_backend=self.secret_backend,
                ),
                self.package_servers(run=run),
            )
        return RunBoundCapabilityListing(
            skills=skills[:CAPABILITY_LIST_LIMIT],
            skills_not_listed=max(0, len(skills) - CAPABILITY_LIST_LIMIT),
            mcp_servers=tuple(
                BoundMcpServer(
                    connect_id=item.connect_id,
                    description=item.description,
                    can_be_called=item.can_be_called,
                )
                for item in servers[:CAPABILITY_LIST_LIMIT]
            ),
            mcp_servers_not_listed=max(0, len(servers) - CAPABILITY_LIST_LIMIT),
        )

    def package_servers(self, *, run: RunRecord) -> tuple[PackageMcpServer, ...]:
        return self.package_servers_for(run.configuration)

    def package_servers_for(
        self, configuration: ResolvedContext
    ) -> tuple[PackageMcpServer, ...]:
        """The immutable package launch facts of this Context's configuration."""

        view = self.configurations.runtime_for(configuration)
        context_id = configuration.lineage[-1].context_id
        servers: list[PackageMcpServer] = []
        for selection in configuration.plugins:
            binding = selection.binding
            if binding is None:
                continue
            package = self.use_cases.exact_pinned_package(self.runtime, binding)
            contents = read_plugin_package_contents(
                package.content, expected_digest=binding.content_digest
            )
            declarations = contents.mcp_servers().declarations
            apps = package.manifest.perdura_extension.codex_apps
            if declarations:
                root = view.package_root(binding)
                data_root = self.plugin_data_root(context_id, binding.name)
                servers.extend(
                    McpPackageServer(
                        plugin_name=str(binding.name),
                        declaration=declaration,
                        package_root=root,
                        data_root=data_root,
                        owner=IMProfileOwner.context(selection.origin.context_id),
                    )
                    for declaration in declarations
                )
            servers.extend(
                CodexAppPackageServer(
                    plugin_name=str(binding.name),
                    declaration=declaration,
                    owner=IMProfileOwner.context(selection.origin.context_id),
                )
                for declaration in apps
            )
        return tuple(servers)

    def active_skills(
        self, *, run: RunRecord, tool_docs: ToolDocsSnapshot | None = None
    ) -> tuple[AgentDataPlaneSkill, ...]:
        """Each active Skill's body, teaching only calls ``tool_docs`` offers."""

        return self.skills_for_configuration(
            configuration=run.configuration,
            pins=run.execution_skills,
            tool_docs=tool_docs,
        )

    def skills_for_configuration(
        self,
        *,
        configuration: ResolvedContext,
        pins: tuple[ExecutionSkillPin, ...],
        tool_docs: ToolDocsSnapshot | None = None,
    ) -> tuple[AgentDataPlaneSkill, ...]:
        """Read the pinned Skill bodies from an admitted configuration."""

        effective = {
            item.declaration.name: item
            for item in self.use_cases.effective_skills(
                self.runtime,
                configuration=configuration,
            )
        }
        registry = self.configurations.runtime_for(configuration).registry
        snapshot = tool_docs or registry.build_context_tool_docs_snapshot(configuration)
        skills: list[AgentDataPlaneSkill] = []
        for pin in pins:
            selected = effective.get(pin.name)
            if selected is None or selected.plugin_name != pin.plugin_name:
                raise ValueError(
                    "Admitted Skill pin does not match its frozen Plugin package"
                )
            contents = read_plugin_package_contents(
                selected.content, expected_digest=selected.content_digest
            )
            body = contents.member(selected.declaration.entrypoint).decode("utf-8")
            owner = PluginInstanceKey(
                owner_kind=OwnerScopeKind.CONTEXT,
                owner_id=str(selected.origin.context_id),
                name=str(selected.plugin_name),
                plugin_version=str(selected.plugin_version),
            )
            skills.append(
                AgentDataPlaneSkill(
                    name=pin.name,
                    content=registry.taught_skill_body(
                        owner=owner.registry_key,
                        skill=pin.name,
                        body=body,
                        snapshot=snapshot,
                    ),
                    source=selected.declaration.entrypoint,
                )
            )
        return tuple(skills)


@dataclass(frozen=True)
class RunPluginArtifactProvisioner:
    use_cases: PluginUseCases
    runtime: PluginCatalogRuntime
    storage_guard: Callable[[], None]

    async def __call__(
        self, *, run: RunRecord, roots: ContextFilesystemRoots, marker_root: Path
    ) -> tuple[ArtifactCopyResult, ...]:
        self.storage_guard()
        results: list[ArtifactCopyResult] = []
        for selected in run.configuration.plugins:
            binding = selected.binding
            if binding is None:
                continue
            source = self.use_cases.exact_pinned_package(self.runtime, binding)
            package = ResolvedPluginPackage(
                name=binding.name,
                version=binding.version,
                content=source.content,
                content_digest=binding.content_digest,
                manifest=source.manifest,
            )
            pin = PinnedPluginArtifactBinding(
                name=binding.name,
                version=binding.version,
                content_digest=binding.content_digest,
                manifest=source.manifest,
            )
            for scope, root in (
                (ArtifactCopyScope.CONTEXT, roots.shared),
                (ArtifactCopyScope.RUN, roots.shared),
            ):
                copied = await to_thread.run_sync(
                    partial(
                        materialize_pinned_plugin_artifacts,
                        binding=pin,
                        package=package,
                        scope=scope,
                        target_root=root,
                        marker_root=marker_root,
                        storage_guard=self.storage_guard,
                    )
                )
                results.extend(copied)
        return tuple(results)
