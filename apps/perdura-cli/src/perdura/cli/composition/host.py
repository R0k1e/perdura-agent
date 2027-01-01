"""CLI dependency binding at the process composition root.

A command that opens no Host, reads no provider and connects nowhere loads none
of those compositions: each is imported by the call that needs it.
"""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from perdura.cli.context import CliDependencies
from perdura.infra.config.paths import (
    InstanceSelection,
    bind_instance_selection,
    reset_instance_selection,
    resolve_instance_selection,
)
from perdura.infra.plugin.python_dependencies import activate_plugin_python_site
from perdura.infra.telemetry.startup import startup_session
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)

if TYPE_CHECKING:
    from perdura.app.application_services import (
        ApplicationServices,
        SettingsCommandServices,
    )
    from perdura.app.backend_dashboard import BackendServerState
    from perdura.sdk import Client
    from pydantic import BaseModel


class LocalApplicationServicesFactory:
    """Open the Host composition, or the settings composition alone."""

    @asynccontextmanager
    async def open(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
        backend_server_state: BackendServerState,
        shutdown_deadline: float | None = None,
    ) -> AsyncIterator[ApplicationServices]:
        """Open resident services inside the local CLI run interval."""

        host = importlib.import_module("perdura.bootstrap.application_host")
        with startup_session() as startup:
            startup.mark_cli_run_start()
            async with host.DefaultApplicationServicesFactory().open(
                config=config,
                store_root=store_root,
                shutdown_deadline=shutdown_deadline,
                backend_server_state=backend_server_state,
            ) as services:
                yield services

    def open_settings_command(
        self, *, config: BaseModel | None, store_root: Path
    ) -> AbstractAsyncContextManager[SettingsCommandServices]:
        settings = importlib.import_module("perdura.bootstrap.settings_command")
        return settings.open_settings_command(config=config, store_root=store_root)


class SdkClientFactory:
    def connect(
        self, base_url: str, *, token_file: Path | None, instance_root: Path
    ) -> AbstractAsyncContextManager[Client]:
        remote = importlib.import_module("perdura.cli.composition.remote_client")
        return remote.connect_remote_client(
            base_url, token_file=token_file, instance_root=instance_root
        )


def build_cli_dependencies(*, selection: InstanceSelection) -> CliDependencies:
    def provider_dependencies():
        provider = importlib.import_module("perdura.cli.composition.provider")
        return provider.build_cli_provider_dependencies(paths=selection.paths)

    return CliDependencies(
        build_provider_dependencies=provider_dependencies,
        application_factory=LocalApplicationServicesFactory(),
        store_root=selection.paths.instance_dir,
        instance_explicit=selection.explicit,
        remote_client_factory=SdkClientFactory(),
        backend_server_state=build_local_only_backend_server_state(),
    )


@dataclass(frozen=True)
class DefaultCliInvocationFactory:
    def open(
        self,
        *,
        explicit_instance: Path | None,
        invocation_dir: Path,
    ) -> tuple[CliDependencies, Callable[[], None]]:
        selection, close_selection = select_cli_instance(
            explicit_instance=explicit_instance,
            invocation_dir=invocation_dir,
        )
        try:
            dependencies = build_cli_dependencies(selection=selection)
        except BaseException:
            close_selection()
            raise
        return dependencies, close_selection


def select_cli_instance(
    *, explicit_instance: Path | None, invocation_dir: Path
) -> tuple[InstanceSelection, Callable[[], None]]:
    selection = resolve_instance_selection(
        explicit_instance=explicit_instance,
        invocation_dir=invocation_dir,
    )
    token = bind_instance_selection(selection)
    activate_plugin_python_site(selection.paths.instance_dir)
    return selection, lambda: reset_instance_selection(token)


__all__ = [
    "DefaultCliInvocationFactory",
    "build_cli_dependencies",
    "select_cli_instance",
]
