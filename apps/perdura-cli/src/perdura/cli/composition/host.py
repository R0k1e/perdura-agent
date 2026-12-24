"""CLI dependency binding at the process composition root.

Every composition a command runs is named by reference and resolved when the
command runs (`resolution.py`), so this module imports none of them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.cli.composition.resolution import (
    PROVIDER_DEPENDENCIES,
    CliCompositions,
    ResolvedApplicationServicesFactory,
    ResolvedRemoteClientFactory,
)
from perdura.cli.context import CliDependencies
from perdura.infra.config.paths import (
    InstanceSelection,
    bind_instance_selection,
    reset_instance_selection,
    resolve_instance_selection,
)
from perdura.infra.plugin.python_dependencies import activate_plugin_python_site
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)


def build_cli_dependencies(*, selection: InstanceSelection) -> CliDependencies:
    compositions = CliCompositions()
    return CliDependencies(
        build_provider_dependencies=lambda: compositions.resolve(PROVIDER_DEPENDENCIES)(
            paths=selection.paths
        ),
        application_factory=ResolvedApplicationServicesFactory(compositions),
        compositions=compositions,
        store_root=selection.paths.instance_dir,
        instance_explicit=selection.explicit,
        remote_client_factory=ResolvedRemoteClientFactory(compositions),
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
