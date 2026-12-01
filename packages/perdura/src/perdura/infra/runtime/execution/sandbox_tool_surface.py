"""Sandbox capabilities from the invocation's exact selected Plugin runtime."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    ToolClassSpec,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.specification import ToolSpec
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.tool_links import link_map_for_tools
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.directives import RunActivation


@dataclass(frozen=True)
class SandboxToolSurface:
    """Immutable per-Run plugin surface copied into one sandbox bootstrap."""

    builtin_module_specs: tuple[BuiltinModuleSpec, ...]
    top_level_tool_specs: tuple[ToolClassSpec, ...]
    tool_docs_snapshot: ToolDocsSnapshot | None
    venv_python: Path | None


class SandboxPluginRuntime(Protocol):
    @property
    def registry(self) -> PluginRegistry: ...


class SandboxRuntimeQueries(Protocol):
    def runtime_for(self, configuration: ResolvedContext) -> SandboxPluginRuntime: ...


class SandboxToolSurfaceResolver(Protocol):
    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
    ) -> SandboxToolSurface: ...


@dataclass(frozen=True)
class ProductionRunToolSurfaceResolver:
    """Build tools from this invocation's exact materialized Plugin runtime."""

    configurations: SandboxRuntimeQueries
    tool_spec_filter: Callable[[ToolSpec], bool] | None = None

    def __call__(
        self, *, instance_root: Path, activation: RunActivation
    ) -> SandboxToolSurface:
        del instance_root
        selected = self.configurations.runtime_for(
            activation.run.configuration
        ).registry
        snapshot = selected.build_context_tool_docs_snapshot(
            activation.run.configuration
        )
        tool_specs = snapshot.tool_specs
        if self.tool_spec_filter is not None:
            tool_specs = tuple(
                spec for spec in tool_specs if self.tool_spec_filter(spec)
            )
            snapshot = selected.build_tool_docs_snapshot(
                tool_specs=tool_specs,
                extra_withdrawn_modules=frozenset(snapshot.withdrawn_modules),
            )
        link_map = link_map_for_tools(tool_specs)
        return SandboxToolSurface(
            builtin_module_specs=tuple(selected.build_module_specs_for(link_map)),
            top_level_tool_specs=tuple(
                ToolClassSpec.model_validate(spec)
                for spec in selected.build_top_level_tool_specs_for(link_map)
            ),
            tool_docs_snapshot=snapshot,
            venv_python=None,
        )
