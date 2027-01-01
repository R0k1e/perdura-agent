"""The CLI inventory: each command's implementation is imported when it is selected.

Root help and a command that opens no Host therefore import neither the Host
composition nor the settings composition.
"""

from __future__ import annotations

import importlib
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import typer
from perdura.cli.protocol_stdout import reserve_protocol_stdout
from typer._click import Command, Context
from typer._click.shell_completion import CompletionItem
from typer.core import DEFAULT_MARKUP_MODE, MarkupMode, TyperCommand, TyperGroup


@dataclass(frozen=True)
class CommandDeclaration:
    name: str
    module: str
    attribute: str
    help: str
    group: bool = False
    structured_output: bool = False


COMMAND_DECLARATIONS = (
    CommandDeclaration(
        "start",
        "perdura.cli.composition.startup",
        "start_command",
        "Start the dashboard and public SDK application host.",
    ),
    CommandDeclaration(
        "stop",
        "perdura.cli.composition.stop",
        "stop_command",
        "Stop the Host supervisor for this Instance and wait for shutdown.",
    ),
    CommandDeclaration(
        "status",
        "perdura.cli.composition.status",
        "status_command",
        "Print a short summary of this Instance and its Host.",
        structured_output=True,
    ),
    CommandDeclaration(
        "update",
        "perdura.cli.composition.update",
        "update_command",
        "Check for a newer Perdura release and execute a supported local upgrade path.",
    ),
    CommandDeclaration(
        "dashboard",
        "perdura.cli.composition.startup",
        "dashboard_command",
        "Sign in to the running Host's browser Dashboard without entering a token.",
    ),
    CommandDeclaration(
        "api-token",
        "perdura.cli.composition.api_token",
        "api_token_app",
        "Locate or rotate the selected Instance API credential.",
        True,
    ),
    CommandDeclaration(
        "run",
        "perdura.cli.commands.run",
        "run_command",
        "Create one Context and emit exactly one Context completion JSON object.",
        structured_output=True,
    ),
    CommandDeclaration(
        "session",
        "perdura.cli.commands.session",
        "session_command",
        "Exchange UTF-8 NDJSON protocol objects over stdin and stdout.",
        structured_output=True,
    ),
    CommandDeclaration(
        "export",
        "perdura.cli.composition.export",
        "export_app",
        "Export Perdura task evidence or operational diagnostics.",
        True,
        structured_output=True,
    ),
    CommandDeclaration(
        "provider",
        "perdura.cli.commands.provider",
        "provider_app",
        "Configure inference providers.",
        True,
        structured_output=True,
    ),
    CommandDeclaration(
        "remote-access",
        "perdura.cli.composition.remote_access",
        "remote_access_app",
        "Inspect and configure private-network access to this host.",
        True,
    ),
    CommandDeclaration(
        "observe",
        "perdura.cli.composition.observe_commands",
        "observe_app",
        "Read Context usage and trace detail without a Dashboard connection.",
        True,
        structured_output=True,
    ),
    CommandDeclaration(
        "settings",
        "perdura.cli.composition.settings",
        "settings_app",
        "Read and change instance settings without a Dashboard connection.",
        True,
        structured_output=True,
    ),
    CommandDeclaration(
        "plugin-deps",
        "perdura.cli.composition.plugin_dependencies",
        "plugin_deps_app",
        "Install or inspect the Python dependencies Builtin Plugins need on demand.",
        True,
    ),
    CommandDeclaration(
        "uninstall",
        "perdura.cli.composition.uninstall",
        "uninstall_command",
        "Remove the Instance, launcher, PATH blocks, checkout and keyring secrets Perdura installed.",
    ),
    CommandDeclaration(
        "context",
        "perdura.cli.commands.context",
        "context_app",
        "List Contexts on a running Host with the Agent layer of each.",
        True,
        structured_output=True,
    ),
    CommandDeclaration(
        "workspace",
        "perdura.cli.commands.workspace",
        "workspace_app",
        "List, show, archive, restore, or delete workspaces on a running Host.",
        True,
        structured_output=True,
    ),
)


def _declared_implementation(declaration: CommandDeclaration) -> Command:
    """Import one selected declaration and build its command from its Typer definition."""

    implementation = getattr(
        importlib.import_module(declaration.module), declaration.attribute
    )
    if declaration.group:
        command = typer.main.get_command(implementation)
        command.name = declaration.name
        command.help = declaration.help
    else:
        selected = typer.Typer(add_completion=False)
        selected.command(declaration.name, help=declaration.help)(implementation)
        command = typer.main.get_command(selected)
    if declaration.structured_output:
        _reserve_command_stdout(command)
    return command


def _reserve_command_stdout(command: Command) -> None:
    if command.callback is not None:
        command.callback = reserve_protocol_stdout()(command.callback)
    if isinstance(command, TyperGroup):
        for child in command.commands.values():
            _reserve_command_stdout(child)


class DeclaredCommand(TyperCommand):
    def __init__(self, declaration: CommandDeclaration) -> None:
        super().__init__(name=declaration.name, help=declaration.help)
        self._declaration = declaration
        self._resolved: Command | None = None
        self._resolution_lock = threading.RLock()

    def _resolve(self) -> Command:
        with self._resolution_lock:
            if self._resolved is None:
                self._resolved = _declared_implementation(self._declaration)
            return self._resolved

    def make_context(
        self,
        info_name: str | None,
        args: list[str],
        parent: Context | None = None,
        **extra: object,
    ) -> Context:
        return self._resolve().make_context(info_name, args, parent=parent, **extra)

    def shell_complete(self, ctx: Context, incomplete: str) -> list[CompletionItem]:
        return self._resolve().shell_complete(ctx, incomplete)


class DeclaredCommandGroup(TyperGroup):
    def __init__(
        self,
        *,
        name: str | None = None,
        commands: dict[str, Command] | Sequence[Command] | None = None,
        rich_markup_mode: MarkupMode = DEFAULT_MARKUP_MODE,
        rich_help_panel: str | None = None,
        suggest_commands: bool = True,
        invoke_without_command: bool = False,
        no_args_is_help: bool = False,
        subcommand_metavar: str | None = None,
        result_callback: Callable[..., object] | None = None,
        **attrs: object,
    ) -> None:
        super().__init__(
            name=name,
            commands=commands,
            rich_markup_mode=rich_markup_mode,
            rich_help_panel=rich_help_panel,
            suggest_commands=suggest_commands,
            invoke_without_command=invoke_without_command,
            no_args_is_help=no_args_is_help,
            subcommand_metavar=subcommand_metavar,
            result_callback=result_callback,
            **attrs,
        )
        for declaration in COMMAND_DECLARATIONS:
            self.add_command(DeclaredCommand(declaration))
