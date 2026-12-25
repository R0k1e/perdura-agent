"""Plugin capabilities from the exact canonical package and runtime view."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.notice.agent_context import AgentDataPlaneSkill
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
    ToolRuntimeConfigServicePort,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.infra.plugin.package_archive import read_plugin_package_contents
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.primitive.identities import ContextId, PluginName
from perdura.primitive.text import clip_cell

# What the prompt names of the Skills that are not active: this many, each in
# one line of at most this many characters. skill.list() has the rest.
INACTIVE_SKILL_LIMIT = 24
INACTIVE_SKILL_LINE_CHARS = 320
# What the prompt names of effective MCP servers; mcp.list() has the rest.
MCP_SERVER_LISTING_LIMIT = 24
MCP_SERVER_LINE_CHARS = 320


def format_mcp_server_lines(
    servers: Sequence[EffectiveMcpServer],
    *,
    exclude: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Bounded prompt lines for effective MCP servers, marking unauthorized ones."""

    listed = [
        server
        for server in sorted(servers, key=lambda item: item.connect_id)
        if server.connect_id not in exclude
    ]
    lines: list[str] = []
    for server in listed[:MCP_SERVER_LISTING_LIMIT]:
        suffix = "" if server.can_be_called else " (waiting for authorization)"
        description = " ".join(server.description.split())
        if description:
            limit = max(MCP_SERVER_LINE_CHARS - len(suffix), len(server.connect_id))
            label = clip_cell(
                f"{server.connect_id}: {description}", limit, at_word=True
            )
        else:
            label = server.connect_id
        lines.append(f"{label}{suffix}")
    if left_out := len(listed) - len(lines):
        lines.append(f"{left_out} more: await mcp.list()")
    return tuple(lines)


@dataclass(frozen=True)
class RunBoundCapabilities:
    use_cases: PluginUseCases
    runtime: PluginCatalogRuntime
    configurations: ContextRuntimeQueries
    plugin_data_root: Callable[[ContextId, PluginName], Path]

    def package_servers_for(
        self, configuration: BuiltContext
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
                root = view.package(binding).root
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

    def inactive_skill_lines(
        self, configuration: ResolvedContext, pins: tuple[ExecutionSkillPin, ...]
    ) -> tuple[str, ...]:
        """Each Skill of this configuration that ``pins`` does not hold, by name."""

        active = {pin.name for pin in pins}
        skills = [
            item.declaration
            for item in self.use_cases.effective_skills(
                self.runtime, configuration=configuration
            )
            if item.declaration.name not in active
        ]
        lines = [
            clip_cell(
                f"{skill.name}: "
                + " ".join((skill.when_to_use or skill.description).split()),
                INACTIVE_SKILL_LINE_CHARS,
                at_word=True,
            )
            for skill in skills[:INACTIVE_SKILL_LIMIT]
        ]
        if left_out := len(skills) - len(lines):
            lines.append(f"{left_out} more: await skill.list()")
        return tuple(lines)

    def effective_mcp_servers(
        self,
        configuration: BuiltContext,
        *,
        runtime_config: ToolRuntimeConfigServicePort,
    ) -> tuple[EffectiveMcpServer, ...]:
        """Configured and package MCP servers effective for this Context."""

        registry = self.configurations.runtime_for(configuration).registry
        servers = registry.read_mcp_effective_servers(
            runtime_config, self.package_servers_for(configuration)
        )
        return tuple(sorted(servers, key=lambda item: item.connect_id))

    def mcp_server_lines(
        self,
        configuration: BuiltContext,
        *,
        runtime_config: ToolRuntimeConfigServicePort,
        exclude: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        """Configured and package MCP servers, naming those waiting for authorization."""

        return format_mcp_server_lines(
            self.effective_mcp_servers(configuration, runtime_config=runtime_config),
            exclude=exclude,
        )

    def skills_for_configuration(
        self,
        *,
        configuration: BuiltContext,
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
        snapshot = tool_docs or registry.context_tool_docs(configuration)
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
