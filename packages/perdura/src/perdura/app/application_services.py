"""Application contract shared by resident composition roots and adapters."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.app.backend_dashboard import (
    BackendApplicationService,
    BackendServerState,
)
from perdura.app.channel_use_cases import ChannelApplicationService
from perdura.app.context_activity_use_cases import ContextActivityApplicationService
from perdura.app.context_actor_access import ContextActorAccess
from perdura.app.context_completion import ContextCompletionApplicationService
from perdura.app.context_creation import ContextCreation
from perdura.app.context_deletion_use_cases import ContextDeletionApplicationService
from perdura.app.context_exports import ContextExportsApplicationService
from perdura.app.context_lifecycle_use_cases import (
    ContextLifecycleApplicationService,
)
from perdura.app.context_plugin_use_cases import ContextPluginApplicationService
from perdura.app.context_settings_use_cases import ContextSettingsApplicationService
from perdura.app.context_step_queries import ContextStepApplicationService
from perdura.app.context_use_cases import ContextApplicationService
from perdura.app.dashboard_search import DashboardSearchApplicationService
from perdura.app.diagnostics_queries import DiagnosticsApplicationService
from perdura.app.event_use_cases import EventApplicationService
from perdura.app.file_use_cases import FileApplicationService
from perdura.app.health import HealthApplicationService
from perdura.app.interaction_use_cases import (
    InteractionApplicationService,
    SecretInteractionApplicationService,
)
from perdura.app.mcp_oauth_use_cases import McpOAuthApplicationServicePort
from perdura.app.memory_queries import MemoryApplicationService
from perdura.app.message_history import MessageHistoryApplicationService
from perdura.app.plugin.catalog import PluginCatalogRuntime, PluginLibraryRuntime
from perdura.app.plugin.service import PluginApplicationService
from perdura.app.plugin_port_use_cases import PluginPortApplicationService
from perdura.app.provider_configuration_service import ProviderConfigurationPort
from perdura.app.runtime_queries import RuntimeQueries
from perdura.app.settings_use_cases import (
    InstanceSettingsRuntime,
    SettingsApplicationService,
)
from perdura.app.setup_dashboard_service import (
    SetupApplicationServicePort,
)
from perdura.app.update_use_cases import UpdateApplicationService
from perdura.app.webhook_use_cases import WebhookApplicationService
from perdura.app.work_item_use_cases import WorkItemApplicationService
from pydantic import BaseModel


class ApplicationRuntime(ContextActorAccess, PluginCatalogRuntime, Protocol):
    """Native Context execution and Instance administration capabilities."""


@dataclass(frozen=True)
class ApplicationServices:
    """One already-open runtime and every service bound to its authority."""

    runtime: ApplicationRuntime
    context_creation: ContextCreation
    context_completion: ContextCompletionApplicationService
    work_items: WorkItemApplicationService
    contexts: ContextApplicationService
    activity: ContextActivityApplicationService
    context_settings: ContextSettingsApplicationService
    context_plugins: ContextPluginApplicationService
    context_lifecycle: ContextLifecycleApplicationService
    context_deletion: ContextDeletionApplicationService
    context_exports: ContextExportsApplicationService
    steps: ContextStepApplicationService
    diagnostics: DiagnosticsApplicationService
    history: MessageHistoryApplicationService
    search: DashboardSearchApplicationService
    events: EventApplicationService
    plugin_library_runtime: PluginLibraryRuntime
    setup: SetupApplicationServicePort
    health: HealthApplicationService
    runtime_queries: RuntimeQueries
    channels: ChannelApplicationService
    interactions: InteractionApplicationService
    secret_interactions: SecretInteractionApplicationService
    files: FileApplicationService
    memory: MemoryApplicationService
    updates: UpdateApplicationService
    webhooks: WebhookApplicationService
    plugin_ports: PluginPortApplicationService
    plugins: PluginApplicationService
    settings: SettingsApplicationService
    backend: BackendApplicationService
    provider_configuration: ProviderConfigurationPort
    mcp_oauth: McpOAuthApplicationServicePort


@dataclass(frozen=True)
class SettingsCommandServices:
    """The minimal capability a single Instance settings Command needs.

    Opened through `ApplicationServicesFactory.open_settings_command`
    instead of the full resident `.open`/`.open_http` composition: a
    settings Command skips resident-runtime machinery. It keeps
    the exclusive instance lock, current-state validation, and the
    Command/Message append pipeline, and skips Task-execution-shaped
    machinery (`ProcessBroker`'s subprocess, `ZMQHub`, full builtin-plugin
    driver convergence, Job recovery/quarantine, resident Job-supervisor
    startup) that a settings write never needs.

    `settings` and `runtime` expose the same already-built
    `SettingsUseCases`/`InstanceLifecycle` objects this composition already
    constructs for `provider_configuration`, so `perdura.cli.commands.settings`
    (`perdura settings get`/`set`) can join this one lighter composition
    instead of opening the full resident `ApplicationServices` for a plain
    instance-settings read or write.
    """

    provider_configuration: ProviderConfigurationPort
    settings: SettingsApplicationService
    runtime: InstanceSettingsRuntime


class ApplicationServicesFactory(Protocol):
    """Sole lifecycle authority used by an embedded application adapter."""

    def open(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
        backend_server_state: BackendServerState,
        shutdown_deadline: float | None = None,
    ) -> AbstractAsyncContextManager[ApplicationServices]: ...

    def open_settings_command(
        self,
        *,
        config: BaseModel | None,
        store_root: Path,
    ) -> AbstractAsyncContextManager[SettingsCommandServices]: ...


__all__ = [
    "ApplicationRuntime",
    "ApplicationServices",
    "ApplicationServicesFactory",
    "SettingsCommandServices",
]
