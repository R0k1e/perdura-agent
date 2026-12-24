"""Immutable dependencies supplied to one CLI invocation through Typer context."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import typer

if TYPE_CHECKING:
    from perdura.app.application_services import ApplicationServicesFactory
    from perdura.app.backend_dashboard import BackendServerState
    from perdura.app.provider_configuration import ProviderListResult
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


@dataclass(frozen=True)
class CliDependencies:
    build_provider_dependencies: Callable[
        [], AbstractContextManager[CliProviderDependencies]
    ]
    application_factory: ApplicationServicesFactory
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


def cli_dependencies(context: typer.Context) -> CliDependencies:
    """What the root command bound for the selected Instance."""

    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError(
            "CLI dependencies are unavailable; "
            f"dependency_type={type(dependencies).__qualname__!r}"
        )
    return dependencies


__all__ = [
    "CliDependencies",
    "CliInvocationFactory",
    "CliProviderDependencies",
    "ProviderCliSmokeTester",
    "RemoteClientFactory",
    "cli_dependencies",
]
