"""The CLI's one resolution point for the compositions its commands run.

The command table imports declarations only. A command names the composition
it runs by reference (`perdura.cli.compositions`), and this module imports that
reference the first time the command runs, so ``perdura --help`` and a command that opens no Host import
neither the Host composition nor the settings composition. It is the CLI
counterpart of the Host's plugin implementation resolver.
"""

from __future__ import annotations

import importlib
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import typer
from perdura.cli.context import CliCompositionReference, CliProviderDependencies
from perdura.cli.protocol_stdout import reserve_protocol_stdout
from typer._click import Command
from typer.core import TyperGroup

if TYPE_CHECKING:
    from perdura.app.application_services import (
        ApplicationServices,
        ApplicationServicesFactory,
        SettingsCommandServices,
    )
    from perdura.app.backend_dashboard import BackendServerState
    from perdura.infra.config.paths import PerduraPaths
    from perdura.sdk import Client
    from pydantic import BaseModel


class CliCompositionResolutionError(RuntimeError):
    """The composition a command names could not be imported as it declared."""

    def __init__(self, reference: CliCompositionReference[object], cause: str) -> None:
        self.module = reference.module
        self.attribute = reference.attribute
        super().__init__(
            f"CLI composition {reference.module}.{reference.attribute} could not "
            f"be resolved: {cause}"
        )


class CliCompositions:
    """Resolve each command's composition when the command runs."""

    def resolve[Composition](
        self, reference: CliCompositionReference[Composition]
    ) -> Composition:
        module = importlib.import_module(reference.module)
        resolved = getattr(module, reference.attribute, None)
        if not isinstance(resolved, reference.interface):
            raise CliCompositionResolutionError(
                reference,
                f"expected {reference.interface.__qualname__}; "
                f"found {type(resolved).__qualname__}",
            )
        return resolved


@runtime_checkable
class ApplicationServicesFactoryConstructor(Protocol):
    def __call__(self) -> ApplicationServicesFactory: ...


@runtime_checkable
class OpenSettingsCommand(Protocol):
    def __call__(
        self, *, config: BaseModel | None, store_root: Path
    ) -> AbstractAsyncContextManager[SettingsCommandServices]: ...


@runtime_checkable
class BuildProviderDependencies(Protocol):
    def __call__(
        self, *, paths: PerduraPaths
    ) -> AbstractContextManager[CliProviderDependencies]: ...


@runtime_checkable
class OpenLocalCliApplication(Protocol):
    def __call__(
        self, inner: AbstractAsyncContextManager[ApplicationServices]
    ) -> AbstractAsyncContextManager[ApplicationServices]: ...


HOST_APPLICATION_SERVICES = CliCompositionReference(
    module="perdura.bootstrap.application_host",
    attribute="DefaultApplicationServicesFactory",
    interface=ApplicationServicesFactoryConstructor,
)
SETTINGS_COMMAND = CliCompositionReference(
    module="perdura.bootstrap.settings_command",
    attribute="open_settings_command",
    interface=OpenSettingsCommand,
)
PROVIDER_DEPENDENCIES = CliCompositionReference(
    module="perdura.cli.composition.provider",
    attribute="build_cli_provider_dependencies",
    interface=BuildProviderDependencies,
)
LOCAL_CLI_APPLICATION_OPEN = CliCompositionReference(
    module="perdura.cli.composition.local_run",
    attribute="open_local_cli_application",
    interface=OpenLocalCliApplication,
)


@dataclass(frozen=True)
class ResolvedApplicationServicesFactory:
    """The application factory a command uses, resolving its composition on call.

    Opening resident services resolves the Host composition and owns the local
    CLI run interval until first inference; opening the settings composition
    resolves only that.
    """

    compositions: CliCompositions

    def open(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
        backend_server_state: BackendServerState,
        shutdown_deadline: float | None = None,
    ) -> AbstractAsyncContextManager[ApplicationServices]:
        factory = self.compositions.resolve(HOST_APPLICATION_SERVICES)()
        wrap = self.compositions.resolve(LOCAL_CLI_APPLICATION_OPEN)
        return wrap(
            factory.open(
                config=config,
                store_root=store_root,
                shutdown_deadline=shutdown_deadline,
                backend_server_state=backend_server_state,
            )
        )

    def open_settings_command(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
    ) -> AbstractAsyncContextManager[SettingsCommandServices]:
        return self.compositions.resolve(SETTINGS_COMMAND)(
            config=config, store_root=store_root
        )


__all__ = [
    "HOST_APPLICATION_SERVICES",
    "LOCAL_CLI_APPLICATION_OPEN",
    "PROVIDER_DEPENDENCIES",
    "SETTINGS_COMMAND",
    "CliCompositionResolutionError",
    "CliCompositions",
    "ResolvedApplicationServicesFactory",
]


def resolve_cli_command(
    *,
    module: str,
    attribute: str,
    name: str,
    help_text: str,
    group: bool,
    structured_output: bool,
) -> Command:
    """Resolve one selected declaration using its existing Typer definitions."""
    implementation = getattr(importlib.import_module(module), attribute)
    if group:
        if not isinstance(implementation, typer.Typer):
            raise TypeError(f"CLI group {module}.{attribute} is not a Typer app")
        command = typer.main.get_command(implementation)
        command.name = name
        command.help = help_text
        if structured_output:
            _reserve_command_stdout(command)
        return command
    if not callable(implementation):
        raise TypeError(f"CLI command {module}.{attribute} is not callable")
    selected = typer.Typer(add_completion=False)
    selected.command(name, help=help_text)(implementation)
    command = typer.main.get_command(selected)
    if structured_output:
        _reserve_command_stdout(command)
    return command


def _reserve_command_stdout(command: Command) -> None:
    if command.callback is not None:
        command.callback = reserve_protocol_stdout()(command.callback)
    if isinstance(command, TyperGroup):
        for child in command.commands.values():
            _reserve_command_stdout(child)


@runtime_checkable
class RemoteClientConnect(Protocol):
    def __call__(
        self, base_url: str, *, token_file: Path | None, instance_root: Path
    ) -> AbstractAsyncContextManager[Client]: ...


REMOTE_CLIENT_CONNECT = CliCompositionReference(
    module="perdura.cli.composition.remote_client",
    attribute="connect_remote_client",
    interface=RemoteClientConnect,
)


@dataclass(frozen=True)
class ResolvedRemoteClientFactory:
    compositions: CliCompositions

    def connect(
        self, base_url: str, *, token_file: Path | None, instance_root: Path
    ) -> AbstractAsyncContextManager[Client]:
        return self.compositions.resolve(REMOTE_CLIENT_CONNECT)(
            base_url, token_file=token_file, instance_root=instance_root
        )
