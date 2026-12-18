"""`perdura plugin-deps` -- install the Python dependencies Plugins need on demand."""

from __future__ import annotations

import typer
from perdura.cli.compositions import PLUGIN_DEPS_INSTALL, PLUGIN_DEPS_STATUS
from perdura.cli.context import (
    CliCompositionReference,
    CliDependencies,
    PluginDependencyOperation,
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


def _operate(
    context: typer.Context,
    reference: CliCompositionReference[PluginDependencyOperation],
    plugin_names: list[str],
) -> None:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("plugin-deps CLI dependencies are unavailable")
    try:
        lines = dependencies.compositions.resolve(reference)(
            instance_root=dependencies.store_root,
            plugin_names=tuple(plugin_names),
        )
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    for line in lines:
        typer.echo(line)


@plugin_deps_app.command("install")
def install(context: typer.Context, plugins: list[str] = PLUGINS_ARGUMENT) -> None:
    """Install the named Builtin Plugins' declared Python dependencies."""
    _operate(context, PLUGIN_DEPS_INSTALL, plugins)


@plugin_deps_app.command("status")
def status(
    context: typer.Context, plugins: list[str] = STATUS_PLUGINS_ARGUMENT
) -> None:
    """Show whether each Plugin's declared Python dependencies are importable."""
    _operate(context, PLUGIN_DEPS_STATUS, plugins or [])
