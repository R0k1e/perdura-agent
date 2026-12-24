"""External bootstrap with real configuration providers, commands, CAS and secrets."""

from pathlib import Path
from unittest.mock import MagicMock

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.runtime_settings import MCPServerConfig, MCPSettingsView
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.file_use_cases import BackendFileAccess, FileUseCases
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
)
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.instance.transitions import (
    INSTANCE_TRANSITIONS,
    apply_instance_fact,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.resource.models import ResourceScope
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.plugins.builtin.mcp.config_provider import McpPluginConfigProvider
from perdura.plugins.builtin.telegram.provider import build_provider_spec
from perdura.primitive.identities import LogPosition, MessageId, PluginName

from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _Materializer, _Runtime, _Snapshots
from helpers.process_scratch import process_scratch_for_tests


class _InstanceResources:
    def __init__(self, runtime):
        self.runtime = runtime

    def snapshot(self):
        return self.runtime.state.resources

    def writable(self):
        return True

    async def submit(self, command):
        return await self.runtime.submit_instance(command)


class _BootstrapRuntime(_Runtime):
    def __init__(self, registry, root, declarations):
        super().__init__(registry, declarations=declarations)
        self.root = root
        self.store = ContentAddressedResourceStore(root / "cas")
        self.resources = ResourceApplicationService(
            scope=ResourceScope.INSTANCE,
            store=self.store,
            access=_InstanceResources(self),
        )
        self.instance_definitions = EffectiveMessageDefinitionRegistry(
            build_instance_message_definitions()
        )
        self.instance_commands = build_instance_command_definitions(
            message_definitions=self.instance_definitions,
            resource_integrity_validator=self._verify_resource,
        )
        self.instance_submissions = []

    def _verify_resource(self, record, state):
        self.store.verify(record)
        return True

    def instance_resource_service(self):
        return self.resources

    async def submit_instance(self, command):
        definition = self.instance_commands.resolve(command.name)
        assert definition.authorizer(command.data, self.state)
        facts = definition.decision(command.data, self.state)
        for fact in facts:
            if fact.meta.name in INSTANCE_TRANSITIONS:
                # A core fact changes its object as the Instance writer applies it.
                updated = apply_instance_fact(self.state, fact)
            else:
                # A Plugin-declared fact keeps its own reducer.
                updated = self.instance_definitions.resolve_current(
                    fact.meta.name
                ).reducer(self.state, fact)
            assert isinstance(updated, InstanceState)
            self.state = updated
        self.instance_submissions.append(command)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(len(facts)),
            message_ids=tuple(fact.meta.id for fact in facts),
        )

    async def configuration_for_held(self, state, run_id=None):
        assert self.queries is not None
        return await self.queries.configuration_for_held(state, run_id)

    def filesystem_roots(self, context_id, run_id=None):
        raise AssertionError("Mount bootstrap never projects Run filesystem roots")

    def context_resource_service(self, context_id):
        raise AssertionError("Mount bootstrap never uploads Context resources")


def _refuse_egress(endpoint):
    raise AssertionError("Configuration cannot open network egress")


class _RejectAgent:
    async def current(self, caller):
        return (await self.snapshot(caller)).current_view()

    async def snapshot(self, caller):
        raise AssertionError("Trusted operator bootstrap cannot use Agent authority")

    async def target(self, caller, target_context_id, access):
        raise AssertionError("Trusted operator bootstrap cannot use Agent authority")

    async def submit_target(self, caller, target_context_id, command):
        raise AssertionError("Trusted operator bootstrap cannot use Agent authority")

    async def read_target_command_receipt(self, caller, target_context_id, command_id):
        raise AssertionError("Trusted operator bootstrap cannot use Agent authority")


def bootstrap_harness(
    tmp_path, *, selected=("tool-mcp", "telegram"), inherited_servers=()
):
    registry = PluginRegistry()
    archive = CanonicalPluginArchiveAdapter(
        process_scratch_for_tests(),
        validate_declarations=validate_plugin_declaration_shape,
    )
    builtin = (
        Path(__file__).resolve().parents[2] / "src" / "perdura" / "plugins" / "builtin"
    )
    packages = tuple(archive.build(builtin / name) for name in ("mcp", "telegram"))
    for package in packages:
        registry.record_plugin_package(
            PluginPackageRegistration(
                manifest=package.manifest,
                root=builtin
                / ("mcp" if package.manifest.name == "tool-mcp" else "telegram"),
                content=package.content,
                content_digest=package.content_digest,
                provided_surfaces=frozenset(),
            )
        )
    registry.register_gateway(
        build_provider_spec(_refuse_egress), declared_by="telegram"
    )
    bindings = tuple(
        PluginBinding(
            name=package.manifest.name,
            version=package.manifest.version,
            content_digest=package.content_digest,
            binding_message_id=MessageId(f"bound:{package.manifest.name}"),
        )
        for package in packages
        if package.manifest.name in selected
    )
    mcp = next(package for package in packages if package.manifest.name == "tool-mcp")
    configurations = (
        ()
        if not inherited_servers
        else (
            ContextPluginConfiguration(
                name=PluginName("tool-mcp"),
                configuration_message_id=MessageId("parent-mcp"),
                config=ValidatedPluginConfig(
                    content_digest=mcp.content_digest,
                    values=MCPSettingsView(
                        servers=tuple(
                            MCPServerConfig.model_validate(server)
                            for server in inherited_servers
                        ),
                        mcp_eager_activation=True,
                    ).model_dump(mode="json"),
                ),
            ),
        )
    )
    runtime = _BootstrapRuntime(
        registry,
        tmp_path,
        ContextDeclarations(
            plugin_bindings=bindings, plugin_configurations=configurations
        ),
    )
    backend = SecretOperationBackend(
        tmp_path / "operations.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    config = build_test_config_service(
        tmp_path, secret_backend=backend, instance_state=lambda: runtime.state
    )
    settings = SettingsUseCases(backend, config)
    plugins = PluginUseCases(
        registry,
        config,
        settings,
        MagicMock(spec=SetupDashboardPort),
        MagicMock(spec=PluginRuntimeLifecycle),
        archive,
        MagicMock(spec=PluginAssetGrantAuthority),
        lambda manifest, available: (),
    )
    materializer = _Materializer(
        registry,
        providers={
            PluginName("tool-mcp"): McpPluginConfigProvider(),
            PluginName("telegram"): IMPluginConfigProvider(registry),
        },
    )
    queries = ContextRuntimeQueries(
        _Snapshots(runtime),
        coordinator=runtime.coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    runtime.queries = queries
    context_plugins = ContextPluginUseCases(
        runtime,
        configurations=queries,
        plugins=plugins,
        settings=settings,
        config=config,
        secret_backend=backend,
        agent_access=_RejectAgent(),
    )
    files = FileUseCases(
        runtime=runtime,
        clock=runtime.command_time,
        backend_files=MagicMock(spec=BackendFileAccess),
    )
    bootstrap = ExternalContextBootstrap(
        runtime=runtime,
        queries=queries,
        contexts=runtime,
        plugins=plugins,
        context_plugins=context_plugins,
        files=files,
    )
    return bootstrap, runtime, backend, registry
