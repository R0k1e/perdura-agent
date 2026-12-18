"""The CLI inventory, resolved through its composition boundary on selection."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from perdura.cli.composition.resolution import resolve_cli_command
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
        "dashboard",
        "perdura.cli.commands.dashboard",
        "dashboard_command",
        "Sign in to the running Host's browser Dashboard without entering a token.",
    ),
    CommandDeclaration(
        "api-token",
        "perdura.cli.commands.api_token",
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
        "perdura.cli.commands.export",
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
        "perdura.cli.commands.remote_access",
        "remote_access_app",
        "Inspect and configure private-network access to this host.",
        True,
    ),
    CommandDeclaration(
        "observe",
        "perdura.cli.commands.observe",
        "observe_app",
        "Read Context usage and trace detail without a Dashboard connection.",
        True,
        structured_output=True,
    ),
    CommandDeclaration(
        "settings",
        "perdura.cli.commands.settings",
        "settings_app",
        "Read and change instance settings without a Dashboard connection.",
        True,
        structured_output=True,
    ),
    CommandDeclaration(
        "plugin-deps",
        "perdura.cli.commands.plugin_deps",
        "plugin_deps_app",
        "Install or inspect the Python dependencies Builtin Plugins need on demand.",
        True,
    ),
    CommandDeclaration(
        "uninstall",
        "perdura.cli.commands.uninstall",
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


class DeclaredCommand(TyperCommand):
    def __init__(self, declaration: CommandDeclaration) -> None:
        super().__init__(name=declaration.name, help=declaration.help)
        self._declaration = declaration
        self._resolved: Command | None = None
        self._resolution_lock = threading.RLock()

    def _resolve(self) -> Command:
        with self._resolution_lock:
            if self._resolved is None:
                self._resolved = resolve_cli_command(
                    module=self._declaration.module,
                    attribute=self._declaration.attribute,
                    name=self._declaration.name,
                    help_text=self._declaration.help,
                    group=self._declaration.group,
                    structured_output=self._declaration.structured_output,
                )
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
