"""Immutable dependencies supplied to one CLI invocation through Typer context."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from perdura.app.application_services import ApplicationServicesFactory
    from perdura.app.backend_dashboard import BackendServerState
    from perdura.app.provider_configuration import ProviderListResult
    from perdura.app.update_models import ProductUpdateSummary
    from perdura.cli.host_supervisor import HostLaunch
    from perdura.contracts.dashboard.setup import (
        ProviderTestRequest,
        ProviderTestResponse,
    )
    from perdura.sdk import Client


class ProviderCliSmokeTester(Protocol):
    async def test_provider(
        self,
        request: ProviderTestRequest,
    ) -> ProviderTestResponse: ...


@dataclass(frozen=True)
class CliProviderDependencies:
    configuration: ProviderListResult
    smoke_tester: ProviderCliSmokeTester
    # Tests the saved default model with its stored credential.
    test_default_model: Callable[[], Awaitable[ProviderTestResponse]]


class RemoteClientFactory(Protocol):
    def connect(
        self, base_url: str, *, token_file: Path | None, instance_root: Path
    ) -> AbstractAsyncContextManager[Client]: ...


@runtime_checkable
class ApiTokenOperation(Protocol):
    def __call__(self, *, instance_root: Path) -> Path: ...


@runtime_checkable
class PluginDependencyOperation(Protocol):
    """Report lines of one Plugin dependency operation; raises `ValueError` on refusal."""

    def __call__(
        self, *, instance_root: Path, plugin_names: tuple[str, ...]
    ) -> tuple[str, ...]: ...


@runtime_checkable
class StartApplicationHost(Protocol):
    def __call__(
        self,
        *,
        port: int | None,
        stop_on_stdin_eof: bool,
        open_browser: bool,
    ) -> int: ...


@runtime_checkable
class RunApplicationHost(Protocol):
    def __call__(
        self,
        *,
        port: int | None,
        stop_on_stdin_eof: bool,
        open_browser: bool,
        check_and_stop: bool,
        launch: HostLaunch | None,
        ready_fd: int | None,
    ) -> int: ...


@runtime_checkable
class AttachToRunningHost(Protocol):
    def __call__(self, *, instance_root: Path, open_browser: bool) -> int | None: ...


@runtime_checkable
class OpenRunningDashboard(Protocol):
    def __call__(self, *, instance_root: Path, open_browser: bool) -> int: ...


@runtime_checkable
class DiagnoseOperation(Protocol):
    def __call__(
        self,
        *,
        context_id: str | None,
        output: Path | None,
        include_descendants: bool = False,
    ) -> int: ...


@runtime_checkable
class UninstallOperation(Protocol):
    def __call__(self, *, instance_root: Path, keep_data: bool, yes: bool) -> int: ...


@runtime_checkable
class TrajectoryExportOperation(Protocol):
    def __call__(
        self,
        *,
        context_id: str,
        output: Path | None,
    ) -> int: ...


@runtime_checkable
class StatusOperation(Protocol):
    def __call__(self, *, port: int | None, json_output: bool) -> int: ...


@runtime_checkable
class BooleanOptionOperation(Protocol):
    def __call__(self, *, no_sudo: bool) -> int: ...


@runtime_checkable
class ProductUpdateSummaryOperation(Protocol):
    def __call__(self, *, current_backend_version: str) -> ProductUpdateSummary: ...


@runtime_checkable
class TextOperation(Protocol):
    def __call__(self) -> str: ...


@runtime_checkable
class ExitCodeOperation(Protocol):
    def __call__(self) -> int: ...


@dataclass(frozen=True)
class CliCompositionReference[Composition]:
    """One composition callable a command runs, named by module and attribute.

    ``interface`` is the runtime-checkable Protocol the command calls it
    through, so what is imported is checked against what its caller needs.
    """

    module: str
    attribute: str
    interface: type[Composition]


class CliCompositionResolver(Protocol):
    def resolve[Composition](
        self, reference: CliCompositionReference[Composition]
    ) -> Composition: ...


@dataclass(frozen=True)
class CliDependencies:
    build_provider_dependencies: Callable[
        [], AbstractContextManager[CliProviderDependencies]
    ]
    application_factory: ApplicationServicesFactory
    compositions: CliCompositionResolver
    store_root: Path
    instance_explicit: bool
    remote_client_factory: RemoteClientFactory
    backend_server_state: BackendServerState


@runtime_checkable
class CliInvocationFactory(Protocol):
    def open(
        self,
        *,
        explicit_instance: Path | None,
        invocation_dir: Path,
    ) -> tuple[CliDependencies, Callable[[], None]]: ...


__all__ = [
    "ApiTokenOperation",
    "AttachToRunningHost",
    "BooleanOptionOperation",
    "CliCompositionReference",
    "CliCompositionResolver",
    "CliDependencies",
    "CliInvocationFactory",
    "CliProviderDependencies",
    "DiagnoseOperation",
    "ExitCodeOperation",
    "PluginDependencyOperation",
    "ProductUpdateSummaryOperation",
    "ProviderCliSmokeTester",
    "RemoteClientFactory",
    "RunApplicationHost",
    "StartApplicationHost",
    "StatusOperation",
    "TextOperation",
    "TrajectoryExportOperation",
]
