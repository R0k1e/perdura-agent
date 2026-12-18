"""Bind `perdura plugin-deps` to the Plugin dependency installer."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.manifest import PluginManifest
from perdura.infra.plugin.python_dependencies import (
    PluginDependencyInstallError,
    activate_plugin_python_site,
    install_command_for,
    install_plugin_python_dependencies,
    requirement_spec,
)
from perdura.infra.plugin.validation_rules import check_python_dependencies
from perdura.infra.runtime.builtin_plugin_packages import (
    shipped_builtin_plugin_packages,
)


def _declaring_manifests() -> dict[str, PluginManifest]:
    return {
        package.manifest.name: package.manifest
        for package in shipped_builtin_plugin_packages()
        if package.manifest.python_dependencies
    }


def _select(plugin_names: tuple[str, ...]) -> list[PluginManifest]:
    declaring = _declaring_manifests()
    if not plugin_names:
        return [declaring[name] for name in sorted(declaring)]
    unknown = [name for name in plugin_names if name not in declaring]
    if unknown:
        raise ValueError(
            f"No Builtin Plugin named {', '.join(map(repr, unknown))} declares "
            f"Python dependencies; Plugins that do: {', '.join(sorted(declaring))}"
        )
    return [declaring[name] for name in dict.fromkeys(plugin_names)]


def install_plugin_dependencies(
    *, instance_root: Path, plugin_names: tuple[str, ...]
) -> tuple[str, ...]:
    lines: list[str] = []
    for manifest in _select(plugin_names):
        try:
            result = install_plugin_python_dependencies(
                instance_dir=instance_root, plugin=manifest
            )
        except PluginDependencyInstallError as error:
            raise ValueError(f"{manifest.name}: {error}") from error
        provisioned = (
            f"; provisioned {', '.join(result.provisioned)}"
            if result.provisioned
            else ""
        )
        lines.append(
            f"{manifest.name}: installed {', '.join(result.requirements)} "
            f"into {result.root}{provisioned}"
        )
    lines.append("Restart the Host to load the Plugin.")
    return tuple(lines)


def plugin_dependencies_status(
    *, instance_root: Path, plugin_names: tuple[str, ...]
) -> tuple[str, ...]:
    activate_plugin_python_site(instance_root)
    lines: list[str] = []
    for manifest in _select(plugin_names):
        missing = check_python_dependencies(manifest)
        requirements = ", ".join(map(requirement_spec, manifest.python_dependencies))
        if missing:
            lines.append(
                f"{manifest.name}: missing {requirements}; "
                f"run `{install_command_for(manifest.name)}`"
            )
        else:
            lines.append(f"{manifest.name}: installed {requirements}")
    return tuple(lines)
