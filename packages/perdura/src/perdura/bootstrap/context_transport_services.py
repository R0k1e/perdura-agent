"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol, runtime_checkable

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.email import (
    EmailConnection,
    EmailDeliveryRoute,
    EmailLeaseAdoptionPort,
    EmailOperationContext,
)
from perdura.abi.plugin.gateway import GatewayProfile, IMEvent
from perdura.abi.plugin.gateway_catalog import supports_restored_im_adapter
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.im_profile import (
    IMPluginConfig,
    IMPluginProfileConfig,
    resolve_im_profile_owner,
)
from perdura.abi.plugin.module_reference import package_module_reference
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    contribution_owner_chain,
)
from perdura.abi.plugin.security import (
    SecretArg,
    SecretBindingMetadata,
    SecretResolverPort,
)
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.service import resolve_instance_secret_value
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_secret_writes import ContextSecretWriter
from perdura.app.email_certificates import EmailCertificateSourcePort
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.email_delivery_use_cases import EmailDeliveryUseCases
from perdura.app.email_ingress_use_cases import EmailInboundService
from perdura.app.email_refresh_grants import EmailRefreshGrants
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.gateway_session_use_cases import (
    GatewaySessionUseCases,
    StandardGatewayProfileActivator,
    StandardGatewayProfileFailureReporter,
)
from perdura.app.im_delivery_use_cases import IMDeliveryUseCases
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import (
    ContextIMAdapterConfig,
    InstanceIMAdapterConfig,
    project_context_im_profiles,
    project_context_runtime_config,
)
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.settings_use_cases import SettingsUseCases, remember_always_allow
from perdura.app.webhook_ingress_saga import CommittedIMIngressEnricher
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_residency import ContextResidencyCoordinator
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.gateway.email_operation_port import (
    EmailAdapterConstructor,
    StandardEmailAdapterFactory,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    EffectiveIMProfileOwner,
    IMAdapterRuntime,
    RestoredIMAdapterBuilder,
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.setup.service import SetupService
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ContextId,
    PluginName,
    RunId,
    RuntimeComponentId,
)
from pydantic import TypeAdapter

_SECRET_ARG = TypeAdapter(SecretArg)


@runtime_checkable
class _TelegramWebhookEnricher(Protocol):
    async def __call__(
        self, event: IMEvent, *, egress: HostConfiguredEgressFactory, token: str
    ) -> IMEvent: ...


def compose_email_services(
    *,
    registry: PluginRegistry,
    package_roots: PluginPackageRootStore,
    context_configurations: ContextRuntimeQueries,
    secret_backend: SecretOperationBackend,
    bootstrap: FinalBootstrapConfig,
    host_egress: HostConfiguredEgressFactory,
    plugin_library_runtime: ContextHostRuntime,
    email_certificates: EmailCertificateSourcePort,
    admission: ContextAdmissionCoordinator,
    settings: SettingsUseCases,
) -> tuple[
    Callable[[EmailDeliveryRoute], Awaitable[EmailOperationContext]],
    StandardEmailOperationPort,
]:
    async def email_configuration(
        route: EmailDeliveryRoute,
    ) -> EmailOperationContext:
        name = PluginName("email")
        configuration = await context_configurations.plugin_configuration(
            route.execution.context_id, None
        )
        selected = context_configurations.runtime_for(configuration).registry
        projected = project_context_runtime_config(
            name,
            configuration=configuration,
            registry=selected,
            secret_backend=secret_backend,
        )
        actual_owner = resolve_im_profile_owner(
            projected.read_plugin_config_value_sources(), name=route.name
        )
        if actual_owner != route.owner:
            raise ValueError(
                "Email route differs from admitted configuration provenance"
            )
        return EmailOperationContext(
            config=projected, owner=actual_owner, execution=route.execution
        )

    email_instance = registry.resolve_system_plugin_instance("email")
    email_package = (
        registry.plugin_package("email", email_instance.plugin_version)
        if email_instance is not None
        else None
    )

    def email_adapter_constructor() -> EmailAdapterConstructor:
        if email_package is None:
            raise ValueError(
                "The Host Email adapter requires its admitted Builtin package"
            )
        module_package = package_roots.module_package(
            name=email_package.manifest.name,
            content_digest=email_package.content_digest,
            root=email_package.root,
        )
        constructor = PLUGIN_MODULE_LOADER.resolve(
            module_package,
            package_module_reference(
                module_package,
                module="perdura.plugins.builtin.email.adapter",
                attribute="StandardEmailAdapter",
            ),
        )
        if not isinstance(constructor, EmailAdapterConstructor):
            raise TypeError(
                "The admitted Email adapter constructor has an invalid interface"
            )
        return constructor

    email = StandardEmailOperationPort(
        StandardEmailAdapterFactory(
            adapter_constructor=email_adapter_constructor,
            queue_config=bootstrap.runtime.ingress_queues.email,
            egress=host_egress,
            microsoft_grant=EmailRefreshGrants(
                coordinator=admission,
                instance=plugin_library_runtime,
                contexts=plugin_library_runtime,
                writer=ContextSecretWriter(
                    instance=plugin_library_runtime,
                    contexts=plugin_library_runtime,
                    commands=plugin_library_runtime.commands,
                    settings=settings,
                    component=RuntimeComponentId("email"),
                ),
                settings=settings,
                backend=secret_backend,
            ).select,
        ),
        inbound=EmailInboundService(plugin_library_runtime),
        source_failures=plugin_library_runtime,
        delivery_configuration=email_configuration,
        delivery_transport=EmailDeliveryUseCases(
            plugin_library_runtime,
            context_configurations,
            secret_backend,
            email_certificates,
        ),
        retained_transport=partial(
            EmailConnectionUseCases(
                plugin_library_runtime, email_certificates
            ).materialize_retained_transport,
            configurations=context_configurations,
            backend=secret_backend,
        ),
    )
    return (email_configuration, email)


def compose_im_services(
    *,
    approval_grants: HostApprovalGrants,
    inbound_workspaces: InboundWorkspaces,
    registry: PluginRegistry,
    runtime: InstanceLifecycle,
    secret_backend: SecretOperationBackend,
    bootstrap: FinalBootstrapConfig,
    plugin_library_runtime: ContextHostRuntime,
    context_configurations: ContextRuntimeQueries,
    context_actors: ContextSupervisor,
    setup: SetupService,
    package_roots: PluginPackageRootStore,
    host_egress: HostConfiguredEgressFactory,
) -> tuple[IMAdapterRuntime, ScopedIMRuntimeSupervisor, CommittedIMIngressEnricher]:
    def instance_secret_binding(name: str) -> SecretBindingMetadata | None:
        binding = next(
            (
                item
                for item in runtime.state.settings.secret_bindings
                if item.name == name
            ),
            None,
        )
        if binding is None:
            return None
        return SecretBindingMetadata(
            name=binding.name,
            owner=IMProfileOwner.instance(),
            binding_identity=binding.binding_identity,
        )

    instance_im_config = InstanceIMAdapterConfig(
        runtime=runtime,
        resolver=SecretResolver(
            resolve_instance_secret=lambda name: resolve_instance_secret_value(
                backend=secret_backend,
                instance_state=runtime.state,
                name=name,
            ),
            binding_metadata=instance_secret_binding,
        ),
    )

    def remember(entries, seed):
        return remember_always_allow(runtime, entries, seed=seed)

    instance_ingress = CommunicationIngressService(
        plugin_library_runtime,
        approval_grants=approval_grants,
        workspaces=inbound_workspaces,
        remember_always=remember,
    )
    im_runtime = IMAdapterRuntime(
        builder=RestoredIMAdapterBuilder(
            registry=registry,
            config=instance_im_config,
            ingress_queues=bootstrap.runtime.ingress_queues,
            public_base_url=bootstrap.public_base_url,
        ),
        ingress=instance_ingress,
        failure_reporter=StandardGatewayProfileFailureReporter(runtime),
        source_failures=instance_ingress,
        dashboard_base_url=bootstrap.public_base_url,
    )

    async def scoped_im_config(owner: IMProfileOwner) -> ContextIMAdapterConfig:
        if owner.scope is not OwnerScopeKind.CONTEXT:
            raise ValueError("Scoped IM configuration requires a Context owner")
        configuration = await context_configurations.plugin_configuration(
            ContextId(owner.owner_id), None
        )
        selected = context_configurations.runtime_for(configuration).registry
        return ContextIMAdapterConfig(
            configuration=configuration,
            resolver=ConfiguredContextSecretResolvers(
                configuration,
                secret_backend,
                SameRunSecretWrites(context_actors.resident_state, secret_backend),
            )(context_id=ContextId(owner.owner_id), run_id=None),
            owner=owner,
            inheritance_units=selected.plugin_config_inheritance_units,
        )

    async def scoped_im_registry(owner: IMProfileOwner) -> PluginRegistry:
        if owner.scope is not OwnerScopeKind.CONTEXT:
            raise ValueError("Scoped transport registry requires a Context owner")
        configuration = await context_configurations.plugin_configuration(
            ContextId(owner.owner_id), None
        )
        return context_configurations.runtime_for(configuration).registry

    async def enrich_committed_im_event(
        profile: GatewayProfile, event: IMEvent
    ) -> IMEvent:
        if profile.platform != "telegram":
            raise ValueError("Committed IM enrichment requires a registered provider")
        configuration = (
            instance_im_config
            if profile.owner.scope is OwnerScopeKind.INSTANCE
            else await scoped_im_config(profile.owner)
        )
        if (
            event.source_account_identity is None
            or configuration.account_identity(profile) != event.source_account_identity
        ):
            raise PermissionError(
                "Committed IM media belongs to a different authenticated account"
            )
        selected = (
            registry
            if profile.owner.scope is OwnerScopeKind.INSTANCE
            else await scoped_im_registry(profile.owner)
        )
        instance = selected.resolve_system_plugin_instance("telegram")
        package = (
            selected.plugin_package("telegram", instance.plugin_version)
            if instance is not None
            else None
        )
        if package is None:
            raise ValueError(
                "Committed Telegram enrichment requires its admitted package"
            )
        module_package = package_roots.module_package(
            name=package.manifest.name,
            content_digest=package.content_digest,
            root=package.root,
        )
        enrich = PLUGIN_MODULE_LOADER.resolve(
            module_package,
            package_module_reference(
                module_package,
                module="perdura.plugins.builtin.telegram.adapter",
                attribute="enrich_telegram_webhook_event",
            ),
        )
        if not isinstance(enrich, _TelegramWebhookEnricher):
            raise TypeError(
                "Committed Telegram enrichment must implement its callable port"
            )
        token = configuration.secret_resolver.resolve_persisted_secret_arg(
            _SECRET_ARG.validate_python(
                configuration.restored_config(profile).get("token")
            )
        )
        return await enrich(event, egress=host_egress, token=token)

    scoped_im_runtime = ScopedIMRuntimeSupervisor(
        discovery_records=lambda: runtime.state.gateways.im_discoveries,
        delivery_authorizer=IMDeliveryUseCases(context_configurations).authorize,
        registry=registry,
        ingress_queues=bootstrap.runtime.ingress_queues,
        public_base_url=bootstrap.public_base_url,
        instance_activator=StandardGatewayProfileActivator(
            runtime=runtime,
            transport=im_runtime,
        ),
        instance_transport=im_runtime,
        instance_sessions=GatewaySessionUseCases(runtime),
        config_factory=scoped_im_config,
        ingress_factory=lambda owner, sessions: CommunicationIngressService(
            plugin_library_runtime,
            approval_grants=approval_grants,
            sessions=sessions,
            owner_context_id=ContextId(owner.owner_id),
            workspaces=inbound_workspaces,
            remember_always=remember,
        ),
        replay_configs=partial(
            _scoped_im_replay_configs, context_configurations, secret_backend
        ),
        effective_profiles=partial(
            _effective_im_profiles, context_configurations, secret_backend
        ),
        registry_factory=scoped_im_registry,
        context_is_open=_context_is_open(context_actors),
    )
    setup.bind_profile_activator(scoped_im_runtime)
    setup.bind_im_presence(scoped_im_runtime)
    return (im_runtime, scoped_im_runtime, enrich_committed_im_event)


def _context_is_open(context_actors: ContextSupervisor) -> Callable[[ContextId], bool]:
    def is_open(context_id: ContextId) -> bool:
        try:
            state = context_actors.resident_state(context_id)
        except Exception:
            # A Context whose state is no longer resident has been released.
            return False
        return state.record.lifecycle is ContextLifecycle.OPEN

    return is_open


def compose_delivery_context_callbacks(
    *,
    context_configurations: ContextRuntimeQueries,
    secret_backend: SecretOperationBackend,
    context_actors: ContextSupervisor,
    email: StandardEmailOperationPort,
    runtime: InstanceLifecycle,
    residencies: Callable[[], ContextResidencyCoordinator],
) -> tuple[
    Callable[[ContextState, RunId | None], Awaitable[SecretResolverPort]],
    Callable[[EmailConnection, EmailOperationContext], Awaitable[Callable[[], None]]],
]:
    async def delivery_secrets(
        state: ContextState, run_id: RunId | None
    ) -> SecretResolverPort:
        configuration = await context_configurations.configuration_for(state, run_id)
        return ConfiguredContextSecretResolvers(
            configuration,
            secret_backend,
            SameRunSecretWrites(context_actors.resident_state, secret_backend),
        )(context_id=state.record.context_id, run_id=run_id)

    async def prepare_email_lease(
        connection: EmailConnection, context: EmailOperationContext
    ) -> Callable[[], None]:
        configuration = await context_configurations.plugin_configuration(
            connection.execution.context_id, None
        )
        selected = context_configurations.runtime_for(configuration)
        authority = selected.driver_registry.resolve_runtime_execution_registrar(
            "email.connect",
            chain=contribution_owner_chain(
                context_lineage=tuple(item.context_id for item in configuration.lineage)
            ),
        )
        if not isinstance(authority, EmailLeaseAdoptionPort):
            raise RuntimeError("Admitted Email driver cannot own the restored lease")
        await residencies().retain_view(connection.execution.context_id, selected)
        return partial(
            authority.adopt,
            connection,
            context,
            email,
            EmailConnectionUseCases(runtime),
        )

    return (delivery_secrets, prepare_email_lease)


async def _resolved_context_im_profiles(
    configurations: ContextRuntimeQueries,
    backend: SecretOperationBackend,
    context_id: ContextId,
    run_id: RunId | None,
) -> tuple[tuple[IMProfileOwner, PluginName, IMPluginProfileConfig], ...]:
    configuration = await configurations.plugin_configuration(context_id, run_id)
    return project_context_im_profiles(
        configuration,
        registry=configurations.runtime_for(configuration).registry,
        secret_backend=backend,
    )


async def _scoped_im_replay_configs(
    configurations: ContextRuntimeQueries,
    backend: SecretOperationBackend,
    context_id: ContextId,
) -> tuple[tuple[IMProfileOwner, PluginName, object], ...]:
    configuration = await configurations.plugin_configuration(context_id, None)
    registry = configurations.runtime_for(configuration).registry
    profiles = project_context_im_profiles(
        configuration, registry=registry, secret_backend=backend
    )
    grouped: dict[tuple[IMProfileOwner, PluginName], list[IMPluginProfileConfig]] = {}
    for owner, name, profile in profiles:
        if supports_restored_im_adapter(registry, str(name)):
            grouped.setdefault((owner, name), []).append(profile)
    return tuple(
        (
            owner,
            name,
            IMPluginConfig(profiles=tuple(items)).model_dump(mode="json"),
        )
        for (owner, name), items in grouped.items()
    )


async def _effective_im_profiles(
    configurations: ContextRuntimeQueries,
    backend: SecretOperationBackend,
    context_id: ContextId,
    run_id: RunId | None,
) -> tuple[EffectiveIMProfileOwner, ...]:
    return tuple(
        EffectiveIMProfileOwner(platform=str(name), name=profile.name, owner=owner)
        for owner, name, profile in await _resolved_context_im_profiles(
            configurations, backend, context_id, run_id
        )
        if profile.enabled
    )
