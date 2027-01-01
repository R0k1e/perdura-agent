"""`perdura plugin-deps`: install the Python dependencies Plugins need on demand."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import typer
from perdura.abi.plugin.manifest import PluginManifest
from perdura.cli.context import cli_dependencies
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

plugin_deps_app = typer.Typer(
    add_completion=False, context_settings={"help_option_names": ["-h", "--help"]}
)

PLUGINS_ARGUMENT = typer.Argument(
    ...,
    help="Builtin Plugin names, for example tool-browser or feishu.",
)
STATUS_PLUGINS_ARGUMENT = typer.Argument(
    None,
    help="Builtin Plugin names; every Plugin with Python dependencies when omitted.",
)


def _declaring_manifests() -> dict[str, PluginManifest]:
    return {
        package.manifest.name: package.manifest
        for package in shipped_builtin_plugin_packages()
        if package.manifest.python_dependencies
    }


def _select(plugin_names: list[str]) -> list[PluginManifest]:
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
    instance_root: Path, plugin_names: list[str]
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
    instance_root: Path, plugin_names: list[str]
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


def _print_report(
    context: typer.Context,
    operation: Callable[[Path, list[str]], tuple[str, ...]],
    plugin_names: list[str],
) -> None:
    try:
        lines = operation(cli_dependencies(context).store_root, plugin_names)
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    for line in lines:
        typer.echo(line)


@plugin_deps_app.command("install")
def install(context: typer.Context, plugins: list[str] = PLUGINS_ARGUMENT) -> None:
    """Install the named Builtin Plugins' declared Python dependencies."""
    _print_report(context, install_plugin_dependencies, plugins)


@plugin_deps_app.command("status")
def status(
    context: typer.Context, plugins: list[str] = STATUS_PLUGINS_ARGUMENT
) -> None:
    """Show whether each Plugin's declared Python dependencies are importable."""
    _print_report(context, plugin_dependencies_status, plugins or [])
