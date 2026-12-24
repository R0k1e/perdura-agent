"""One Context Plugin authority for operator and admitted execution mutations."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Protocol

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import SyscallName
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageAuthority,
    MessageSource,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialReference,
)
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmissionOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.gateway import IMSetupSessionStartRequest, gateway_profile_id
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.im_setup_permission import im_setup_permission
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.permission import PermissionRequirement
from perdura.abi.plugin.runtime_settings import (
    MCP_PLUGIN_NAME,
    MCPServerConfig,
    McpServerRegistration,
)
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretArg,
    SecretBindingMetadata,
    SecretLocalDecision,
    substitute_secret_references,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    authorize_operator_call,
    boundary_result,
)
from perdura.app.config.service import ConfigService
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_settings_use_cases import ContextSettingsRuntime
from perdura.app.messaging_credential_admission import (
    VerifiedMessagingProfile,
    messaging_credential_admissions,
    require_verified_profile_source,
)
from perdura.app.operator_im_setup import OperatorIMSetupAdmission
from perdura.app.plugin.catalog import PluginCatalogRuntime, require_catalog_package_in
from perdura.app.plugin.configuration import (
    lifted_credential_secret_name,
    normalize_plugin_configuration,
    plugin_configuration_refusal,
    plugin_credential_secret_name,
    refused_configuration_view,
    reject_operator_owned_plugin_fields,
    require_removable_plugin_entries,
    validate_agent_config_fields,
)
from perdura.app.plugin.disable_policy import require_context_disable_allowed
from perdura.app.plugin.package import PortablePluginPackage
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_config_view import plugin_config_view
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
    plugin_config_value_source,
    project_context_im_profiles,
    project_context_runtime_config,
)
from perdura.app.secret_operations import SecretOperationPort, effective_secret_bindings
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import IMProfileSnapshot
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
    DashboardContextPluginBindingView,
    DashboardContextPluginConfigView,
    DashboardContextPluginListView,
)
from perdura.contracts.dashboard.plugins import DashboardRefusedPluginConfigView
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextPluginConfiguration
from perdura.kernel.context.operation_source import caller_endpoint
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.plugin_commands import (
    BindContextPlugin,
    ConfigureContextPlugin,
    ContextPluginConfigured,
    DisableContextPlugin,
    ReleaseContextPlugin,
    apply_context_plugin_edit,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.security_commands import ContextSecretChanged
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
    derive_secret_binding_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    InferenceAddress,
    OperationId,
    PluginName,
    RuntimeComponentId,
    SecretName,
)
from pydantic import ValidationError
from returns.result import Result


def _binding_command_name(decision: ContextPluginBindingDecision) -> CommandName:
    return CommandName(
        {
            ContextPluginBindingDecision.BIND: "context.bind_plugin",
            ContextPluginBindingDecision.RELEASE: "context.release_plugin",
            ContextPluginBindingDecision.DISABLE: "context.disable_plugin",
        }[decision]
    )


def _permission_basis(configuration: ResolvedContext) -> list[dict[str, object]]:
    return [
        {
            "origin": item.origin.model_dump(mode="json", include={"context_id"}),
            "permissions": item.permissions.model_dump(mode="json"),
        }
        for item in configuration.permission_scopes
    ]


class ContextPluginAgentAccess(Protocol):
    """The actual executor validates the live Run, Step and Operation here."""

    async def snapshot(self, caller: ContextCaller) -> ContextState: ...
    async def target(
        self, caller: ContextCaller, target_context_id: ContextId, access: FileAccess
    ) -> ContextState: ...
    async def submit_target(
        self, caller: ContextCaller, target_context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    async def read_target_command_receipt(
        self, caller: ContextCaller, target_context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def im_setup_continuation_state(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        deadline_at: float,
    ) -> ContextState: ...
    async def read_im_setup_continuation_receipt(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...
    async def im_setup_continuation_replay_configuration(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        command_id: CommandId,
    ) -> ResolvedContext: ...
    async def im_setup_continuation_replay_profile_name(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        command_id: CommandId,
    ) -> str: ...
    async def submit_im_setup_continuation(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        deadline_at: float,
        command: Command,
    ) -> AppendReceipt: ...


class ContextPluginRuntime(ContextSettingsRuntime, PluginCatalogRuntime, Protocol):
    pass


@dataclass(frozen=True)
class _ContextConfigService:
    config: ConfigService
    registry: PluginRegistry
    name: PluginName
    payload: dict[str, object]
    bindings: Mapping[str, SecretBindingMetadata]

    @property
    def instance_dir(self) -> Path:
        return self.config.instance_dir

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        if name != self.name:
            raise ValueError("Context configuration provider crossed its exact package")
        return dict(self.payload)

    def read_secret_values(self) -> dict[str, str]:
        raise PermissionError("Context configuration disclosure is metadata-only")

    def resolve_secret_value(self, name: str) -> str | None:
        raise PermissionError("Context configuration disclosure is metadata-only")

    def require_plugin_registry(self) -> PluginRegistry:
        return self.registry

    def secret_backend_kind(self) -> str:
        return self.config.secret_backend_kind()

    def secret_configured(self, name: str) -> bool:
        return name in self.bindings


class ContextPluginApplicationService(Protocol):
    async def list(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardContextPluginListView, BoundaryError]: ...
    async def read(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        name: PluginName,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardContextPluginConfigView, BoundaryError]: ...
    async def patch(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        name: PluginName,
        request: ContextPluginConfigPatchRequest,
    ) -> Result[DashboardContextPluginConfigView, BoundaryError]: ...
    async def binding(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        name: PluginName,
        request: ContextPluginBindingRequest,
    ) -> Result[DashboardContextPluginListView, BoundaryError]: ...


class ContextPluginUseCases:
    def __init__(
        self,
        runtime: ContextPluginRuntime,
        *,
        configurations: ContextRuntimeQueries,
        plugins: PluginUseCases,
        settings: SettingsUseCases,
        config: ConfigService,
        secret_backend: SecretOperationPort,
        agent_access: ContextPluginAgentAccess,
    ) -> None:
        self._runtime = runtime
        self._queries = configurations
        self._plugins = plugins
        self._settings = settings
        self._config = config
        self._backend = secret_backend
        self._agent = agent_access

    async def list(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardContextPluginListView, BoundaryError]:
        async def operation():
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                configuration = await self._queries.configuration_for_held(
                    state, inference_id
                )
                return await self._list(state, configuration, inference_id)

        return await boundary_result(operation)

    async def _list(
        self,
        state: ContextState,
        configuration: ResolvedContext,
        inference_id: InferenceAddress | None,
    ) -> DashboardContextPluginListView:
        lineage = await self._queries.lineage_for_held(state)
        leaf = configuration.lineage[-1]
        return DashboardContextPluginListView(
            context_id=state.record.context_id,
            inference_id=inference_id,
            revision=leaf.revision,
            lineage=configuration.lineage,
            read_only=inference_id is not None
            or any(
                node.lifecycle is not ContextLifecycle.OPEN for node in lineage.nodes
            ),
            bindings=tuple(
                DashboardContextPluginBindingView(
                    name=item.name,
                    binding=item.binding,
                    local_binding=item.binding if item.origin == leaf else None,
                    origin=item.origin,
                    disabled=item.binding is None,
                )
                for item in configuration.plugins
            ),
        )

    async def read(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        name: PluginName,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardContextPluginConfigView, BoundaryError]:
        async def operation():
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                configuration = await self._queries.read_configuration_held(
                    state, inference_id
                )
                return await self._read(state, configuration, name, inference_id)

        return await boundary_result(operation)

    def _selection(self, configuration: ResolvedContext, name: PluginName):
        selected = next(
            (item for item in configuration.plugins if item.name == name), None
        )
        if selected is None or selected.binding is None:
            raise LookupError(f"Context has no effective Plugin binding: {name}")
        registry = self._queries.runtime_for(configuration).registry
        owner = PluginInstanceKey(
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=selected.origin.context_id,
            name=name,
            plugin_version=selected.binding.version,
        ).registry_key
        if not registry.has_owner(owner):
            raise ValueError("Exact selected Context Plugin owner is unavailable")
        package = self._plugins.exact_pinned_package(self._runtime, selected.binding)
        return selected, registry, owner, package

    def _refused(
        self,
        configuration: ResolvedContext,
        name: PluginName,
        registry: PluginRegistry,
        owner: str,
        package: PortablePluginPackage,
    ) -> DashboardRefusedPluginConfigView | None:
        """The Context's saved configuration a shipped Builtin does not accept."""

        builtin = registry.plugin_package(str(name), str(package.manifest.version))
        saved = next(
            (
                item.config
                for item in configuration.configuration_scopes[-1].configurations
                if item.name == name
            ),
            None,
        )
        if (
            saved is None
            or builtin is None
            or saved.content_digest == package.content_digest
            or self._runtime.state.plugins.package(name, package.manifest.version)
            is not None
        ):
            return None
        refusal = plugin_configuration_refusal(
            registry,
            builtin,
            saved,
            provider_owner=owner,
        )
        if refusal is None:
            return None
        return refused_configuration_view(refusal, saved)

    async def _read(
        self,
        state: ContextState,
        configuration: ResolvedContext,
        name: PluginName,
        inference_id: InferenceAddress | None,
    ) -> DashboardContextPluginConfigView:
        lineage = await self._queries.lineage_for_held(state)
        # Closure can release materialized views while this read awaits the
        # lineage. Prepare the view immediately before the synchronous projection.
        await self._queries.prepare_configuration(configuration)
        selected, registry, owner, package = self._selection(configuration, name)
        units = registry.plugin_config_inheritance_units(name)
        effective = effective_context_plugin_configuration(
            configuration, name, inheritance_units=units
        )
        projected = project_context_runtime_config(
            name,
            configuration=configuration,
            registry=registry,
            secret_backend=self._backend,
        )
        local = next(
            (
                item.config
                for item in configuration.configuration_scopes[-1].configurations
                if item.name == name
                and selected.binding is not None
                and item.config.content_digest == selected.binding.content_digest
            ),
            None,
        )
        connections: list[dict[str, object]] = []
        for profile_owner, platform, profile in project_context_im_profiles(
            configuration,
            registry=registry,
            secret_backend=self._backend,
            plugin_name=name,
        ):
            profile_id = gateway_profile_id(profile_owner, platform, profile.name)
            retained = self._runtime.state.gateways.profile(profile_id)
            if retained is not None and (
                retained.owner != profile_owner or retained.retired
            ):
                raise ContextRuntimeUnavailableError(state.record.context_id)
            snapshot = IMProfileSnapshot(
                owner=profile_owner,
                platform=platform,
                name=profile.name,
                enabled=profile.enabled,
                configured=True,
            )
            connections.append(
                self._plugins.gateway_connection_view(
                    self._runtime, snapshot
                ).model_dump(mode="python")
            )
        leaf = configuration.lineage[-1]
        view = plugin_config_view(
            manifest=package.manifest,
            registry=registry,
            service=_ContextConfigService(
                self._config,
                registry,
                name,
                projected.payload,
                projected.read_secret_bindings(),
            ),
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=leaf.context_id,
            provider_owner=owner,
            read_only=inference_id is not None
            or any(
                node.lifecycle is not ContextLifecycle.OPEN for node in lineage.nodes
            ),
            local_config=local,
            inherited_sources=tuple(
                plugin_config_value_source(item)
                for item in effective.value_sources
                if item.origin != leaf
            ),
            inheritance_units=units,
            gateway_connections=tuple(connections),
            refused_configuration=self._refused(
                configuration, name, registry, owner, package
            ),
        )
        return DashboardContextPluginConfigView(
            context_id=state.record.context_id,
            inference_id=inference_id,
            revision=leaf.revision,
            lineage=configuration.lineage,
            config=view,
        )

    async def patch(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        name: PluginName,
        request: ContextPluginConfigPatchRequest,
    ) -> Result[DashboardContextPluginConfigView, BoundaryError]:
        async def operation():
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call.call, context_id)
                configuration = await self._queries.configuration_for_held(state)

                async def submit(command: Command) -> AppendReceipt:
                    return await self._runtime.submit(call, context_id, command)

                await self._write_held(
                    state,
                    configuration,
                    name,
                    request,
                    call.idempotency_key,
                    RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context-plugin.operator"),
                    ),
                    submit,
                    agent=False,
                    replay=await self._runtime.read_command_receipt(
                        call.call,
                        context_id,
                        derive_ingress_command_id(
                            call.idempotency_key,
                            CommandName("context.configure_plugin"),
                        ),
                    )
                    is not None,
                )
                updated = await self._runtime.snapshot(call.call, context_id)
                return await self._read(
                    updated,
                    await self._queries.read_configuration_held(updated),
                    name,
                    None,
                )

        return await boundary_result(operation)

    async def configure_agent(
        self,
        caller: ContextCaller,
        target_context_id: ContextId,
        name: PluginName,
        request: ContextPluginConfigPatchRequest,
        *,
        idempotency_key: IdempotencyKey,
        secret_inputs: Mapping[str, SecretArg] | None = None,
    ) -> DashboardContextPluginConfigView:
        async with self._runtime.hold():
            source = await self._agent.snapshot(caller)
            state = await self._agent.target(
                caller, target_context_id, FileAccess.READ_WRITE
            )
            configuration = await self._queries.configuration_for_held(state)

            async def submit(command: Command) -> AppendReceipt:
                return await self._agent.submit_target(
                    caller, target_context_id, command
                )

            await self._write_held(
                state,
                configuration,
                name,
                request,
                idempotency_key,
                EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT,
                    endpoint_id=caller_endpoint(source, caller),
                ),
                submit,
                agent=True,
                secret_inputs=secret_inputs,
                replay=await self._agent.read_target_command_receipt(
                    caller,
                    target_context_id,
                    derive_ingress_command_id(
                        idempotency_key, CommandName("context.configure_plugin")
                    ),
                )
                is not None,
            )
            updated = await self._agent.target(
                caller, target_context_id, FileAccess.READ_WRITE
            )
            return await self._read(
                updated,
                await self._queries.read_configuration_held(updated),
                name,
                None,
            )

    async def register_agent_mcp_server(
        self,
        caller: ContextCaller,
        *,
        server: MCPServerConfig,
        expected_revision: int,
        idempotency_key: IdempotencyKey,
    ) -> McpServerRegistration:
        """Add one HTTP server to the caller's own Context, never changing one.

        The Host writes the same typed endpoint and credential provenance
        that preparation authorized, without adding launch options.
        """

        if server.url is None:
            raise ValueError("Registered MCP server requires an HTTP endpoint")
        plugin = PluginName(MCP_PLUGIN_NAME)
        registration = McpServerRegistration(connect_id=server.name, url=server.url)
        async with self._runtime.hold():
            source = await self._agent.snapshot(caller)
            state = await self._agent.target(
                caller, caller.context_id, FileAccess.READ_WRITE
            )
            if (
                await self._agent.read_target_command_receipt(
                    caller,
                    caller.context_id,
                    derive_ingress_command_id(
                        idempotency_key, CommandName("context.configure_plugin")
                    ),
                )
                is not None
            ):
                return registration
            configuration = await self._queries.configuration_for_held(state)
            _selected, registry, _owner, _package = self._selection(
                configuration, plugin
            )
            effective = effective_context_plugin_configuration(
                configuration,
                plugin,
                inheritance_units=registry.plugin_config_inheritance_units(plugin),
            )
            if any(
                item.field_name == "servers" and item.entry_key == server.name
                for item in effective.value_sources
            ):
                raise ValueError(
                    "mcp.register adds a server and never replaces one; this name "
                    f"is already a configured MCP server; name={server.name!r}"
                )
            local = next(
                (
                    item
                    for item in state.record.declarations.plugin_configurations
                    if item.name == plugin
                ),
                None,
            )
            local_values = {} if local is None else local.config.values
            if not isinstance(local_values, dict):
                raise ValueError("MCP configuration values must be an object")
            values: JsonObject = dict(local_values)
            current_servers = values.get("servers", [])
            if not isinstance(current_servers, list):
                raise ValueError("MCP configuration servers must be a list")
            values["servers"] = [
                *current_servers,
                server.model_dump(mode="json"),
            ]

            async def submit(command: Command) -> AppendReceipt:
                return await self._agent.submit_target(
                    caller, caller.context_id, command
                )

            await self._write_held(
                state,
                configuration,
                plugin,
                ContextPluginConfigPatchRequest(
                    expected_revision=expected_revision,
                    values=values,
                    removals=() if local is None else local.config.removals,
                ),
                idempotency_key,
                EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT,
                    endpoint_id=caller_endpoint(source, caller),
                ),
                submit,
                agent=False,
                replay=False,
            )
        return registration

    async def admit_operator_im_setup(
        self,
        call: MutationCallContext,
        request: IMSetupSessionStartRequest,
        session_id: str,
        deadline_at: float,
    ) -> OperatorIMSetupAdmission:
        authorize_operator_call(call.call)
        if request.owner.scope is not OwnerScopeKind.CONTEXT:
            raise ContextAccessDenied(
                "Operator Context setup requires its actual Context owner"
            )
        context_id = ContextId(request.owner.owner_id)
        async with self._runtime.hold():
            state = await self._runtime.snapshot(call.call, context_id)
            await self._runtime.require_context_access_held(context_id)
            configuration = await self._queries.configuration_for_held(state)
            selected, _registry, _owner, _package = self._selection(
                configuration, PluginName(request.platform)
            )
            if selected.binding is None:
                raise ContextAccessDenied(
                    "Operator setup requires its exact Plugin binding"
                )
            return OperatorIMSetupAdmission(
                call=call,
                context_id=context_id,
                binding=selected.binding,
                profile_name=request.name.strip() or "main",
                revision=state.record.revision,
                session_id=session_id,
                deadline_at=deadline_at,
                other_profiles=tuple(
                    profile
                    for profile in IMPluginConfig.model_validate(
                        project_context_runtime_config(
                            selected.binding.name,
                            configuration=configuration,
                            registry=_registry,
                            secret_backend=self._backend,
                        ).read_plugin_config_payload()
                    ).profiles
                    if profile.name != (request.name.strip() or "main")
                ),
            )

    async def configure_operator_im_setup(
        self,
        admission: OperatorIMSetupAdmission,
        values: JsonObject,
        authenticated_profile: VerifiedMessagingProfile | None,
    ) -> None:
        authorize_operator_call(admission.call.call)
        async with self._runtime.hold():
            state = await self._runtime.snapshot(
                admission.call.call, admission.context_id
            )
            configuration = await self._queries.configuration_for_held(state)
            self._require_operator_setup_current(
                admission, state, configuration, values
            )

            async def submit(command: Command) -> AppendReceipt:
                self._require_operator_setup_current(
                    admission, state, configuration, values
                )
                return await self._runtime.submit(
                    admission.call, admission.context_id, command
                )

            await self._write_held(
                state,
                configuration,
                admission.binding.name,
                ContextPluginConfigPatchRequest(
                    expected_revision=admission.revision, values=values
                ),
                admission.call.idempotency_key,
                RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context-plugin.operator-setup"),
                ),
                submit,
                agent=False,
                replay=False,
                operator_setup_admission=admission,
                authenticated_profile=authenticated_profile,
            )

    def _require_operator_setup_current(
        self,
        admission: OperatorIMSetupAdmission,
        state: ContextState,
        configuration: ResolvedContext,
        values: Mapping[str, JsonValue],
    ) -> None:
        authorize_operator_call(admission.call.call)
        selected, _registry, _owner, _package = self._selection(
            configuration, admission.binding.name
        )
        if (
            time() > admission.deadline_at
            or state.record.context_id != admission.context_id
            or state.record.revision != admission.revision
            or selected.binding != admission.binding
        ):
            raise ContextAccessDenied(
                "Operator setup source, revision or Plugin binding changed"
            )
        profiles = IMPluginConfig.model_validate(values).profiles
        if (
            sum(profile.name == admission.profile_name for profile in profiles) != 1
            or tuple(
                profile
                for profile in profiles
                if profile.name != admission.profile_name
            )
            != admission.other_profiles
        ):
            raise ContextAccessDenied("Operator setup changed its admitted profile")

    async def configure_im_setup_continuation(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        plugin_name: str,
        values: Mapping[str, JsonValue],
        continuation_deadline_at: float | None,
        authenticated_profile: VerifiedMessagingProfile | None = None,
    ) -> None:
        """Commit the one profile effect admitted by a native setup lifecycle."""

        if continuation_deadline_at is None:
            raise ContextAccessDenied(
                "IM setup continuation has no active provider phase deadline"
            )
        key = IdempotencyKey(f"im-setup-lifecycle:{lifecycle_operation_id}")
        command_name = CommandName("context.configure_plugin")
        command_id = derive_ingress_command_id(key, command_name)
        async with self._runtime.hold():

            async def commit_once() -> None:
                receipt = await self._agent.read_im_setup_continuation_receipt(
                    context_id,
                    lifecycle_operation_id,
                    session_id,
                    command_id,
                )
                if receipt is not None:
                    original_configuration = (
                        await self._agent.im_setup_continuation_replay_configuration(
                            context_id, lifecycle_operation_id, session_id, command_id
                        )
                    )
                    profile_name = (
                        await self._agent.im_setup_continuation_replay_profile_name(
                            context_id, lifecycle_operation_id, session_id, command_id
                        )
                    )
                    await self._replay_im_setup_configuration(
                        context_id=context_id,
                        plugin_name=plugin_name,
                        command_id=command_id,
                        receipt=receipt,
                        configuration=original_configuration,
                        profile_name=profile_name,
                        values=values,
                        authenticated_profile=authenticated_profile,
                    )
                    return
                state = await self._agent.im_setup_continuation_state(
                    context_id,
                    lifecycle_operation_id,
                    session_id,
                    continuation_deadline_at,
                )
                lifecycle = state.operations.require(lifecycle_operation_id)
                configuration = await self._queries.configuration_for_held(state)
                arguments = lifecycle.request.arguments
                if not isinstance(arguments, dict):
                    raise ContextAccessDenied(
                        "IM setup lifecycle arguments are not an object"
                    )
                raw_binding = arguments.get("provider_binding")
                raw_basis = arguments.get("permission_basis")
                raw_requirement = arguments.get("permission_requirement")
                source_identity = arguments.get("source_operation_id")
                profile_name = arguments.get("name")
                if (
                    not isinstance(raw_binding, dict)
                    or not isinstance(raw_basis, list)
                    or not isinstance(raw_requirement, dict)
                    or not isinstance(source_identity, str)
                    or not isinstance(profile_name, str)
                    or not profile_name.strip()
                ):
                    raise ContextAccessDenied(
                        "IM setup lifecycle is missing its admitted identity or authorization basis"
                    )
                try:
                    im_configuration = IMPluginConfig.model_validate(dict(values))
                except ValidationError as error:
                    raise ContextAccessDenied(
                        "IM setup profile write is not a valid IM configuration"
                    ) from error
                if (
                    sum(item.name == profile_name for item in im_configuration.profiles)
                    != 1
                ):
                    raise ContextAccessDenied(
                        "IM setup profile write does not match its admitted profile identity"
                    )
                try:
                    admitted_binding = PluginBinding.model_validate(raw_binding)
                    requirement = PermissionRequirement.model_validate(raw_requirement)
                except ValueError as error:
                    raise ContextAccessDenied(
                        "IM setup lifecycle authorization basis is invalid"
                    ) from error
                if admitted_binding.name != PluginName(plugin_name):
                    raise ContextAccessDenied(
                        "IM setup continuation changed its exact provider Plugin"
                    )
                current_basis = _permission_basis(configuration)
                if raw_basis != current_basis:
                    raise ContextAccessDenied(
                        "Context permissions changed after IM setup admission"
                    )
                selected, registry, owner, _package = self._selection(
                    configuration, admitted_binding.name
                )
                if selected.binding != admitted_binding:
                    raise ContextAccessDenied(
                        "IM setup provider binding changed after admission"
                    )
                source = state.operations.get(OperationId(source_identity))
                tool_name = None if source is None else source.request.tool_name
                matching_tools = tuple(
                    spec
                    for spec in registry.iter_tool_specs()
                    if spec.qualified_name == tool_name
                )
                if len(matching_tools) != 1 or matching_tools[0].owner != owner:
                    raise ContextAccessDenied(
                        "IM setup provider is no longer registered at its admitted owner"
                    )
                if source is None:
                    raise ContextAccessDenied("IM setup source operation is missing")
                expected_requirement = im_setup_permission(
                    LOCAL_INSTANCE_ID,
                    context_id,
                    platform=str(arguments.get("platform") or ""),
                    name=profile_name,
                    session_id=(
                        session_id
                        if source.request.name == SyscallName("im.setup.refresh")
                        else None
                    ),
                )
                if requirement != expected_requirement:
                    raise ContextAccessDenied(
                        "IM setup changed its admitted resource identity"
                    )
                lineage = await self._queries.lineage_for_held(state)
                current = resolve_context_permissions(
                    lineage,
                    (requirement,),
                    goal_epoch=lineage.nodes[-1].permission_goal_epoch,
                    ownership=(requirement,),
                )
                if not current.permits_effect:
                    raise PermissionError(
                        "Current object permissions refuse IM setup completion"
                    )
                # The Run's endpoint for a Step, the Agent's own for code.
                endpoint_id = (
                    context_endpoint_id(context_id)
                    if lifecycle.run_id is None
                    else run_by_id(state, lifecycle.run_id).responsible_endpoint_id
                )
                request = ContextPluginConfigPatchRequest(
                    expected_revision=state.record.revision,
                    values=dict(values),
                )

                async def submit(command: Command) -> AppendReceipt:
                    return await self._agent.submit_im_setup_continuation(
                        context_id,
                        lifecycle_operation_id,
                        session_id,
                        continuation_deadline_at,
                        command,
                    )

                await self._write_held(
                    state,
                    configuration,
                    admitted_binding.name,
                    request,
                    key,
                    EndpointMessageSource(
                        kind=MessageSourceKind.ENDPOINT,
                        endpoint_id=endpoint_id,
                    ),
                    submit,
                    agent=True,
                    replay=False,
                    lifecycle_operation_id=lifecycle_operation_id,
                    lifecycle_session_id=session_id,
                    authenticated_profile=authenticated_profile,
                )

            # Source and lifecycle execution facts can commit while an admitted
            # setup is finalizing. Retry only the optimistic snapshot conflict;
            # every pass rereads and revalidates the full continuation authority.
            for attempt in range(8):
                try:
                    await commit_once()
                    return
                except ContextCommandRefused as error:
                    if (
                        str(error)
                        not in {
                            "Context changed while reading configuration",
                            "Context Plugin configuration revision is stale",
                            "Context Plugin declaration owner or revision is stale",
                        }
                        or attempt == 7
                    ):
                        raise

    async def _replay_im_setup_configuration(
        self,
        *,
        context_id: ContextId,
        plugin_name: str,
        command_id: CommandId,
        receipt: CommandCommitReceipt,
        configuration: ResolvedContext,
        profile_name: str,
        values: Mapping[str, JsonValue],
        authenticated_profile: VerifiedMessagingProfile | None,
    ) -> None:
        """Validate a settled retry against its original fact and secret operation."""
        message_id = stored_message_id(command_id, receipt.receipt.message_ids)
        if message_id is None:
            raise ContextAccessDenied(
                "IM setup receipt has no exact configuration fact"
            )
        positioned = await self._runtime.get_message(context_id, message_id)
        if (
            positioned is None
            or positioned[2].meta.id != message_id
            or not isinstance(positioned[2].data, ContextPluginConfigured)
            or positioned[2].data.context_id != context_id
            or positioned[2].data.configuration.name != plugin_name
        ):
            raise ContextAccessDenied(
                "IM setup receipt has no exact configuration fact"
            )
        original = positioned[2].data
        selected, registry, owner, package = self._selection(
            configuration, PluginName(plugin_name)
        )
        if (
            selected.binding is None
            or selected.binding.content_digest
            != original.configuration.config.content_digest
        ):
            raise ContextAccessDenied(
                "IM setup retry changed its original provider binding"
            )
        declaring_owner = IMProfileOwner.context(context_id)
        proof = authenticated_profile
        require_verified_profile_source(
            proof,
            platform=plugin_name,
            owner=declaring_owner,
            configuration=IMPluginConfig.model_validate(dict(values)),
        )
        target_admissions = tuple(
            admission
            for admission in original.configuration.credential_admissions
            if admission.account.profile_name == profile_name
        )
        if len(target_admissions) > 1:
            raise ContextAccessDenied("IM setup fact repeats its target admission")
        original_admission = target_admissions[0] if target_admissions else None
        if proof is None:
            if (
                original_admission is not None
                and original_admission.origin
                is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            ):
                raise ContextAccessDenied(
                    "IM setup retry omitted its authenticated evidence"
                )
        elif (
            proof.profile_name != profile_name
            or original_admission is None
            or original_admission.origin
            is not MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            or original_admission.account.owner != declaring_owner
            or original_admission.account.platform != plugin_name
            or original_admission.account.account_identity != proof.account_identity
            or original_admission.account.service_identity != proof.service_identity
            or original_admission.authenticated_credential_fields
            != proof.authenticated_credential_fields
        ):
            raise ContextAccessDenied(
                "IM setup retry changed its original authenticated evidence"
            )
        normalized = normalize_plugin_configuration(
            registry, package, dict(values), provider_owner=owner
        )
        fields = tuple(
            (
                lifted_credential_secret_name(
                    plugin_name,
                    item,
                    scope=OwnerScopeKind.CONTEXT,
                    setup=authenticated_profile,
                    write_key=str(command_id),
                ),
                item.plaintext,
            )
            for item in normalized.credentials
        )
        original_bindings = {}
        for change in original.secret_changes:
            if (
                change.context_id != context_id
                or change.decision is not SecretLocalDecision.BIND
                or change.binding is None
                or change.name in original_bindings
            ):
                raise ContextAccessDenied(
                    "IM setup fact has invalid original secret changes"
                )
            original_bindings[change.name] = change.binding
        field_names = tuple(name for name, _value in fields)
        if len(field_names) != len(set(field_names)) or set(field_names) != set(
            original_bindings
        ):
            raise ContextAccessDenied(
                "IM setup retry changed its exact credential field set"
            )
        for admission in original.configuration.credential_admissions:
            for credential in admission.credentials:
                changed_binding = original_bindings.get(credential.binding.name)
                if changed_binding is not None and (
                    credential.binding.owner != declaring_owner
                    or credential.binding.binding_identity
                    != changed_binding.binding_identity
                ):
                    raise ContextAccessDenied(
                        "IM setup fact has inconsistent credential identities"
                    )
        if proof is not None and original_admission is not None:
            credentials = {
                item.field_name: item.binding for item in original_admission.credentials
            }
            revisions = {
                item.field_name: item.revision
                for item in original_admission.verified_revisions or ()
            }
            for field_name in proof.authenticated_credential_fields:
                credential = credentials.get(field_name)
                changed_binding = (
                    None
                    if credential is None
                    else original_bindings.get(credential.name)
                )
                if (
                    changed_binding is None
                    or revisions.get(field_name) != changed_binding.revision
                ):
                    raise ContextAccessDenied(
                        "IM setup fact has inconsistent authentication revisions"
                    )
        payload = normalized.payload
        if normalized.credentials:
            provider = registry.plugin_config_provider_for_owner(
                PluginName(plugin_name), owner
            )
            if provider is None:
                raise ContextAccessDenied(
                    "IM setup retry has no original configuration provider"
                )
            payload = provider.apply_credential_references(
                payload=payload,
                references=tuple(
                    PluginConfigCredentialReference(
                        field_name=credential.field_name,
                        entry_name=credential.entry_name,
                        secret_name=name,
                    )
                    for credential, (name, _value) in zip(
                        normalized.credentials, fields, strict=True
                    )
                ),
            )
        candidate = original.model_copy(
            update={
                "configuration": original.configuration.model_copy(
                    update={
                        "config": original.configuration.config.model_copy(
                            update={"values": payload}
                        ),
                    }
                ),
            }
        )
        if candidate != original:
            raise ContextAccessDenied(
                "IM setup retry changed its original configuration fact"
            )
        if fields:
            prepared = await self._settings.prepare_context_secret_batch(
                context_id=context_id,
                command_id=command_id,
                fields=fields,
                binding_identities=tuple(
                    (
                        SecretName(name),
                        original_bindings[SecretName(name)].binding_identity,
                    )
                    for name, _value in fields
                ),
            )
            if any(
                item.binding_identity
                != original_bindings[SecretName(item.name)].binding_identity
                or item.revision != original_bindings[SecretName(item.name)].revision
                for item in prepared
            ):
                raise ContextAccessDenied(
                    "IM setup retry changed its original secret revisions"
                )

    async def _write_held(
        self,
        state: ContextState,
        configuration: ResolvedContext,
        name: PluginName,
        request: ContextPluginConfigPatchRequest,
        key: IdempotencyKey,
        source: MessageSource,
        submit: Callable[[Command], Awaitable[AppendReceipt]],
        *,
        agent: bool,
        replay: bool,
        secret_inputs: Mapping[str, SecretArg] | None = None,
        lifecycle_operation_id: OperationId | None = None,
        lifecycle_session_id: str | None = None,
        authenticated_profile: VerifiedMessagingProfile | None = None,
        operator_setup_admission: OperatorIMSetupAdmission | None = None,
    ) -> None:
        if operator_setup_admission is not None:
            if agent or lifecycle_operation_id is not None:
                raise PermissionError("Operator setup cannot borrow an Agent lifecycle")
            self._require_operator_setup_current(
                operator_setup_admission, state, configuration, request.values
            )
        if not replay:
            await self._runtime.require_context_access_held(state.record.context_id)
            if state.record.revision != request.expected_revision:
                raise ContextCommandRefused(
                    "Context Plugin configuration revision is stale"
                )
        selected, registry, owner, package = self._selection(configuration, name)
        if selected.binding is None:
            raise ValueError("Plugin configuration requires its exact effective pin")
        command_name = CommandName("context.configure_plugin")
        command_id = derive_ingress_command_id(key, command_name)
        values = dict(request.values)
        messaging = any(
            spec.platform == str(name) for spec in registry.list_gateway_specs()
        )
        declaring_owner = IMProfileOwner.context(state.record.context_id)
        if (
            authenticated_profile is not None
            and lifecycle_operation_id is None
            and operator_setup_admission is None
        ):
            raise PermissionError("Authenticated setup requires its admitted lifecycle")
        if messaging:
            require_verified_profile_source(
                authenticated_profile,
                platform=str(name),
                owner=declaring_owner,
                configuration=IMPluginConfig.model_validate(values),
            )
        explicit_credentials: list[tuple[str, str]] = []
        if secret_inputs:
            if not agent:
                raise ValueError(
                    "Explicit SecretArg inputs require an admitted Agent call"
                )
            validate_agent_config_fields(
                package,
                params=values,
                secret_args=secret_inputs,
                shape_owned_by_provider=registry.plugin_config_provider_for_owner(
                    name, owner
                )
                is not None,
            )
            for field_name, secret in secret_inputs.items():
                if isinstance(secret, OpaqueSecretRef):
                    reference = secret
                else:
                    secret_name = plugin_credential_secret_name(
                        name,
                        entry_name="configuration",
                        field_name=field_name,
                        scope=OwnerScopeKind.CONTEXT,
                    )
                    explicit_credentials.append((secret_name, secret))
                    reference = OpaqueSecretRef(name=secret_name)
                values[field_name] = reference.model_dump(mode="json")
        # A setup lifecycle's profile write is the Host's, admitted by its own
        # Operation; only a write the Agent composed is held to the operator's fields.
        if agent and lifecycle_operation_id is None:
            reject_operator_owned_plugin_fields(
                registry, package, params=values, provider_owner=owner
            )
        units = registry.plugin_config_inheritance_units(name)
        require_removable_plugin_entries(
            request.removals,
            inheritance_units=units,
            local_values=values,
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=state.record.context_id,
            name=name,
        )
        normalization_values: dict[str, object] = {}
        normalization_values.update(values)
        normalized = normalize_plugin_configuration(
            registry, package, normalization_values, provider_owner=owner
        )
        names = tuple(
            lifted_credential_secret_name(
                name,
                item,
                scope=OwnerScopeKind.CONTEXT,
                setup=authenticated_profile,
                write_key=str(command_id),
            )
            for item in normalized.credentials
        )
        fields = (
            *explicit_credentials,
            *(
                (secret_name, credential.plaintext)
                for secret_name, credential in zip(
                    names, normalized.credentials, strict=True
                )
            ),
        )
        if len({field[0] for field in fields}) != len(fields):
            raise ValueError("Plugin normalization repeated an inline credential")
        prepared = (
            await self._settings.prepare_context_secret_batch(
                context_id=state.record.context_id,
                command_id=command_id,
                fields=fields,
                binding_identities=tuple(
                    (
                        SecretName(secret_name),
                        next(
                            (
                                item.binding_identity
                                for item in state.record.declarations.secret_bindings
                                if item.name == secret_name
                            ),
                            derive_secret_binding_id(
                                command_id, SecretName(secret_name)
                            ),
                        ),
                    )
                    for secret_name, _value in fields
                ),
            )
            if fields
            else ()
        )
        payload = normalized.payload
        if normalized.credentials:
            provider = registry.plugin_config_provider_for_owner(name, owner)
            if provider is None:
                raise ValueError(
                    "Lifted credentials require their exact package provider"
                )
            normalized_bindings = prepared[len(explicit_credentials) :]
            payload = provider.apply_credential_references(
                payload=payload,
                references=tuple(
                    PluginConfigCredentialReference(
                        field_name=credential.field_name,
                        entry_name=credential.entry_name,
                        secret_name=item.name,
                    )
                    for credential, item in zip(
                        normalized.credentials, normalized_bindings, strict=True
                    )
                ),
            )
        bindings = effective_secret_bindings(configuration)
        prepared_names = frozenset(item.name for item in prepared)

        def require_reference(reference: str) -> str:
            if reference not in prepared_names:
                selected_secret = bindings.get(reference)
                if selected_secret is None:
                    raise ValueError(
                        f"Plugin reference has no effective Context secret: {reference}"
                    )
            return reference

        substitute_secret_references(payload, resolve=require_reference)
        admissions = ()
        if messaging:
            original = next(
                (
                    item
                    for item in state.record.declarations.plugin_configurations
                    if item.name == name
                    and item.config.content_digest == selected.binding.content_digest
                ),
                None,
            )
            selected_bindings = {
                str(item.name): (
                    SecretBindingMetadata(
                        name=item.name,
                        owner=IMProfileOwner.context(item.origin.context_id),
                        binding_identity=item.binding.binding_identity,
                    ),
                    item.binding.revision,
                )
                for item in configuration.secrets
                if item.binding is not None
            }
            selected_bindings.update(
                {
                    item.name: (
                        SecretBindingMetadata(
                            name=SecretName(item.name),
                            owner=declaring_owner,
                            binding_identity=item.binding_identity,
                        ),
                        item.revision,
                    )
                    for item in prepared
                }
            )
            admissions = messaging_credential_admissions(
                instance_id=LOCAL_INSTANCE_ID,
                platform=str(name),
                owner=declaring_owner,
                current=IMPluginConfig.model_validate(payload),
                original=IMPluginConfig()
                if original is None
                else IMPluginConfig.model_validate(original.config.values),
                original_admissions=()
                if original is None
                else original.credential_admissions,
                bindings=selected_bindings,
                operator=not agent,
                authenticated_profile=authenticated_profile,
            )
        edit = ConfigureContextPlugin(
            context_id=state.record.context_id,
            expected_revision=request.expected_revision,
            configuration=ContextPluginConfiguration(
                name=name,
                config=ValidatedPluginConfig(
                    content_digest=selected.binding.content_digest,
                    values=payload,
                    removals=request.removals,
                ),
                configuration_message_id=derive_message_id(command_id, 0),
                credential_admissions=admissions,
            ),
            secret_changes=tuple(
                ContextSecretChanged(
                    context_id=state.record.context_id,
                    expected_revision=request.expected_revision,
                    name=SecretName(item.name),
                    decision=SecretLocalDecision.BIND,
                    binding=InstanceSecretBinding(
                        name=SecretName(item.name),
                        revision=item.revision,
                        binding_identity=item.binding_identity,
                    ),
                )
                for item in prepared
            ),
            message_id=derive_message_id(command_id, 0),
            occurred_at=self._runtime.command_time(),
            source=source,
            lifecycle_operation_id=lifecycle_operation_id,
            lifecycle_session_id=lifecycle_session_id,
        )
        if not replay:
            await self._prepare_candidate(state, edit)
        await submit(Command(command_id=command_id, name=command_name, data=edit))
        if prepared:
            settled = await self._queries.current(state.record.context_id)
            await self._settings.finalize_secret_batch(
                prepared, before=state.record, after=settled.record
            )

    async def binding(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        name: PluginName,
        request: ContextPluginBindingRequest,
    ) -> Result[DashboardContextPluginListView, BoundaryError]:
        async def operation():
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call.call, context_id)
                configuration = await self._queries.configuration_for_held(state)
                await self._binding_held(
                    state,
                    configuration,
                    name,
                    request,
                    call.idempotency_key,
                    RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context-plugin.operator"),
                    ),
                    lambda command: self._runtime.submit(call, context_id, command),
                    replay=await self._runtime.read_command_receipt(
                        call.call,
                        context_id,
                        derive_ingress_command_id(
                            call.idempotency_key,
                            _binding_command_name(request.decision),
                        ),
                    )
                    is not None,
                )
                updated = await self._runtime.snapshot(call.call, context_id)
                return await self._list(
                    updated, await self._queries.configuration_for_held(updated), None
                )

        return await boundary_result(operation)

    async def binding_agent(
        self,
        caller: ContextCaller,
        target_context_id: ContextId,
        name: PluginName,
        request: ContextPluginBindingRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> DashboardContextPluginListView:
        async with self._runtime.hold():
            source = await self._agent.snapshot(caller)
            state = await self._agent.target(
                caller, target_context_id, FileAccess.READ_WRITE
            )
            configuration = await self._queries.configuration_for_held(state)
            await self._binding_held(
                state,
                configuration,
                name,
                request,
                idempotency_key,
                EndpointMessageSource(
                    kind=MessageSourceKind.ENDPOINT,
                    endpoint_id=caller_endpoint(source, caller),
                ),
                lambda command: self._agent.submit_target(
                    caller, target_context_id, command
                ),
                replay=await self._agent.read_target_command_receipt(
                    caller,
                    target_context_id,
                    derive_ingress_command_id(
                        idempotency_key, _binding_command_name(request.decision)
                    ),
                )
                is not None,
            )
            updated = await self._agent.target(
                caller, target_context_id, FileAccess.READ_WRITE
            )
            return await self._list(
                updated, await self._queries.configuration_for_held(updated), None
            )

    async def _binding_held(
        self,
        state: ContextState,
        configuration: ResolvedContext,
        name: PluginName,
        request: ContextPluginBindingRequest,
        key: IdempotencyKey,
        source: MessageSource,
        submit: Callable[[Command], Awaitable[AppendReceipt]],
        *,
        replay: bool,
    ) -> None:
        catalog = self._plugins.catalog_packages(self._runtime)
        if not any(package.manifest.name == name for package in catalog):
            raise LookupError(
                f"No installed plugin named {name!r}; read workspace.plugins.list() for available names."
            )
        command_name = _binding_command_name(request.decision)
        command_id = derive_ingress_command_id(key, command_name)
        message_id = derive_message_id(command_id, 0)
        if request.decision is ContextPluginBindingDecision.BIND:
            if (
                str(name) == "tool-browser"
                and BROWSER_TOOL_MODULE
                in self._queries.runtime_for(
                    configuration
                ).registry.withdrawn_tool_modules
            ):
                raise ValueError(
                    "The browser is unavailable because Chromium is missing. Ask the person to install the browser before enabling this plugin."
                )
            if request.version is None:
                raise ValueError("Bind requires an exact package version")
            catalog = self._plugins.catalog_packages(self._runtime)
            package = require_catalog_package_in(catalog, name, request.version)
            self._plugins.require_satisfied_dependencies(
                catalog,
                package.manifest,
                operation="Context Plugin bind",
            )
            edit = BindContextPlugin(
                context_id=state.record.context_id,
                expected_revision=request.expected_revision,
                binding=PluginBinding(
                    name=name,
                    version=request.version,
                    content_digest=package.content_digest,
                    binding_message_id=message_id,
                ),
                message_id=message_id,
                occurred_at=self._runtime.command_time(),
                source=source,
            )
        elif request.decision is ContextPluginBindingDecision.RELEASE:
            edit = ReleaseContextPlugin(
                context_id=state.record.context_id,
                expected_revision=request.expected_revision,
                name=name,
                message_id=message_id,
                occurred_at=self._runtime.command_time(),
                source=source,
            )
        else:
            require_context_disable_allowed(
                catalog,
                name,
                (
                    (item.binding.name, item.binding.version)
                    for item in configuration.plugins
                    if item.binding is not None
                ),
            )
            edit = DisableContextPlugin(
                context_id=state.record.context_id,
                expected_revision=request.expected_revision,
                name=name,
                message_id=message_id,
                occurred_at=self._runtime.command_time(),
                source=source,
            )
        if not replay:
            await self._runtime.require_context_access_held(state.record.context_id)
            await self._prepare_candidate(state, edit)
        await submit(Command(command_id=command_id, name=command_name, data=edit))

    async def _prepare_candidate(
        self,
        state: ContextState,
        edit: BindContextPlugin
        | ConfigureContextPlugin
        | ReleaseContextPlugin
        | DisableContextPlugin,
    ) -> None:
        candidate = apply_context_plugin_edit(state, edit, edit.message_id)
        lineage = await self._queries.lineage_for_held(state)
        candidate_configuration = self._queries.resolve_lineage(
            lineage.model_copy(
                update={"nodes": (*lineage.nodes[:-1], candidate.record)}
            )
        )
        await self._queries.prepare_configuration(candidate_configuration)
