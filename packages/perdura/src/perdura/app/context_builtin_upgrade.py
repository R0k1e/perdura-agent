"""Host start re-pins every Context's local Builtin bindings to the shipped ones.

A local binding nothing in the running Host answers -- a Builtin it no longer
ships or a Catalog package it refuses -- is released in the same fact.

Builtins are part of the running Host. Their digest is the digest of their
source, so a source update changes it without a version change. Before any
Context owner opens, each Context with changed Builtin pins or configuration
commits one native `context.upgrade_builtin_plugins` Command. The same Command
gives each unfinished Run the shipped Builtins; its other Plugins keep their
exact packages.
The change of execution identity is a canonical fact; history is unchanged.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from loguru import logger
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import (
    INSTANCE_OWNER_ID,
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.configuration import (
    normalize_plugin_configuration,
    require_removable_plugin_entries,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.kernel.context.models import (
    ContextDefinitionPin,
    ContextMetadata,
    ContextPluginConfiguration,
)
from perdura.kernel.context.plugin_commands import (
    ContextBuiltinPluginUpgrade,
    RunBuiltinPluginUpgrade,
    RunBuiltinReplacement,
    UpgradeContextBuiltinPlugins,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.plugin_configuration import (
    ValidatedPluginConfig,
    validate_plugin_config_payload,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    RuntimeComponentId,
)
from perdura.primitive.json import canonical_json

UPGRADE_CONTEXT_BUILTIN_PLUGINS = CommandName("context.upgrade_builtin_plugins")


@dataclass(frozen=True, slots=True)
class ContextBuiltinSnapshot:
    metadata: ContextMetadata
    log_position: LogPosition
    bindings: tuple[PluginBinding, ...]
    configurations: tuple[ContextPluginConfiguration, ...]
    disabled_plugins: tuple[PluginName, ...]
    definition_pins: tuple[ContextDefinitionPin, ...]
    unfinished_runs: tuple[RunRecord, ...]


class ContextBuiltinRepinRuntime(Protocol):
    async def read_builtin_snapshot(
        self, context_id: ContextId
    ) -> ContextBuiltinSnapshot: ...
    async def repin_builtins(
        self, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...


class RuntimeDiagnosticSink(Protocol):
    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None: ...


class _ConfigurationNotRetained(ValueError):
    """The shipped Builtin does not accept the retained configuration unchanged."""


class ContextBuiltinRepin:
    def __init__(
        self,
        *,
        runtime: ContextBuiltinRepinRuntime,
        catalog: PluginCatalogRuntime,
        registry: PluginRegistry,
        diagnostics: RuntimeDiagnosticSink,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._runtime = runtime
        self._catalog = catalog
        self._registry = registry
        self._diagnostics = diagnostics
        self._clock = clock

    async def repin_all(self) -> None:
        """Re-pin Context declarations in provisioning order before owners open."""

        shipped = {
            item.manifest.name: item for item in self._registry.list_plugin_packages()
        }
        owners: dict[ContextId, ContextBuiltinSnapshot] = {}
        for entry in self._catalog.state.contexts.entries:
            if entry.phase is not ContextProvisioningPhase.READY:
                continue
            context_id = entry.intent.context_id
            state = await self._runtime.read_builtin_snapshot(context_id)
            if state.metadata.opened_message_id is not None:
                try:
                    state = await self._repin(state, shipped, owners)
                except Exception as error:
                    # Definitions resolve Builtins by name, so this Context
                    # still opens and exposes its retained configuration.
                    logger.opt(exception=error).error(
                        "Context Builtin re-pin failed: context_id={}", context_id
                    )
            owners[context_id] = state

    async def _repin(
        self,
        state: ContextBuiltinSnapshot,
        shipped: dict[PluginName, PluginPackageRegistration],
        owners: dict[ContextId, ContextBuiltinSnapshot],
    ) -> ContextBuiltinSnapshot:
        context_id = state.metadata.context_id
        command_id = derive_ingress_command_id(
            IdempotencyKey(f"builtin-repin:{context_id}:{int(state.log_position)}"),
            UPGRADE_CONTEXT_BUILTIN_PLUGINS,
        )
        message_id = derive_message_id(command_id, 0)
        upgrades: list[ContextBuiltinPluginUpgrade] = []
        releases: list[PluginBinding] = []
        inherited_configurations: list[ContextPluginConfiguration] = []
        retained: list[str] = []
        catalog = self._catalog.state.plugins
        local_names = frozenset(item.name for item in state.bindings)
        configured = {item.name: item for item in state.configurations}
        for binding in sorted(state.bindings, key=lambda item: item.name):
            package = shipped.get(binding.name)
            if package is None and catalog.resolves_to_no_package(
                binding.name, binding.version, builtin_names=frozenset(shipped)
            ):
                # A Builtin this Host no longer ships, or a package it refuses.
                releases.append(binding)
                continue
            if package is None or (binding.version, binding.content_digest) == (
                package.manifest.version,
                package.content_digest,
            ):
                continue
            try:
                original = configured.get(binding.name)
                configuration = (
                    None
                    if original is None
                    else self._configuration(original, context_id, package, message_id)
                )
            except _ConfigurationNotRetained:
                retained.append(str(binding.name))
                continue
            upgrades.append(
                ContextBuiltinPluginUpgrade(
                    old_binding=binding,
                    new_binding=PluginBinding(
                        name=binding.name,
                        version=package.manifest.version,
                        content_digest=package.content_digest,
                        binding_message_id=message_id,
                    ),
                    configuration=configuration,
                )
            )
        for name, original in configured.items():
            package = shipped.get(name)
            if (
                package is None
                or name in local_names
                or name in state.disabled_plugins
                or original.config.content_digest == package.content_digest
                or not _inherits_repin(
                    state.metadata.parent_context_id,
                    name,
                    original.config.content_digest,
                    package,
                    owners,
                )
            ):
                continue
            try:
                inherited_configurations.append(
                    self._configuration(original, context_id, package, message_id)
                )
            except _ConfigurationNotRetained:
                retained.append(str(name))
        runs = tuple(
            upgrade
            for run in state.unfinished_runs
            if (upgrade := self._run_upgrade(run, shipped, message_id, retained))
            is not None
        )
        if retained:
            # The Context still opens: Builtin definitions resolve by name.
            # Only a person can decide how to reconfigure the shipped Builtin.
            self._diagnostics.publish(
                RuntimeDiagnosticDraft(
                    severity=RuntimeDiagnosticSeverity.WARNING,
                    code=RuntimeDiagnosticCode.CONTEXT_BUILTIN_PIN_RETAINED,
                    occurred_at=float(self._clock()),
                    context_id=context_id,
                    summary=(
                        "Builtin pin retained because the shipped Plugin does not "
                        f"accept its saved configuration: {', '.join(dict.fromkeys(retained))}"
                    ),
                )
            )
        if not (upgrades or releases or inherited_configurations or runs):
            return state
        payload = UpgradeContextBuiltinPlugins(
            context_id=context_id,
            expected_revision=state.metadata.revision,
            expected_log_position=int(state.log_position),
            upgrades=tuple(upgrades),
            releases=tuple(releases),
            inherited_configurations=tuple(inherited_configurations),
            runs=runs,
            message_id=message_id,
            occurred_at=self._catalog.command_time(),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("context-builtin-repin"),
            ),
        )
        await self._runtime.repin_builtins(
            context_id,
            Command(
                command_id=command_id,
                name=UPGRADE_CONTEXT_BUILTIN_PLUGINS,
                data=payload,
            ),
        )
        logger.info(
            "Context Builtin pins follow the shipped Builtins: context_id={} "
            "plugins={} inherited_configurations={} released={} runs={}",
            context_id,
            [str(item.old_binding.name) for item in upgrades],
            [str(item.name) for item in inherited_configurations],
            [str(item.name) for item in releases],
            [str(item.run_id) for item in runs],
        )
        return await self._runtime.read_builtin_snapshot(context_id)

    def _run_upgrade(
        self,
        run: RunRecord,
        shipped: dict[PluginName, PluginPackageRegistration],
        message_id: MessageId,
        retained: list[str],
    ) -> RunBuiltinPluginUpgrade | None:
        """The shipped Builtins one unfinished Run goes on with.

        A Builtin that does not accept the Run's saved configuration, or whose
        Skill the Run uses and the Host no longer ships, keeps its old pin. The
        Run then ends with that cause when it starts.
        """

        configuration = run.configuration
        catalog = self._catalog.state.plugins
        stored = {item.name for item in (*catalog.packages, *catalog.refused_packages)}
        used_skills = {pin.plugin_name for pin in run.execution_skills}
        upgrades: list[RunBuiltinReplacement] = []
        releases: list[PluginBinding] = []
        for selected in configuration.plugins:
            binding = selected.binding
            if binding is None:
                continue
            package = shipped.get(binding.name)
            if package is None:
                if binding.name not in stored and binding.name not in used_skills:
                    releases.append(binding)
                continue
            if (binding.version, binding.content_digest) == (
                package.manifest.version,
                package.content_digest,
            ):
                continue
            try:
                for owner_id, config in (
                    *(
                        (scope.origin.context_id, item.config)
                        for scope in configuration.configuration_scopes
                        for item in scope.configurations
                        if item.name == binding.name
                    ),
                    *(
                        (run.invocation.context_id, item.config)
                        for item in configuration.instance_configurations
                        if item.name == binding.name
                    ),
                ):
                    if config.content_digest == binding.content_digest:
                        self._require_accepted(config, owner_id, package)
            except _ConfigurationNotRetained:
                retained.append(str(binding.name))
                continue
            upgrades.append(
                RunBuiltinReplacement(
                    old_binding=binding,
                    new_binding=PluginBinding(
                        name=binding.name,
                        version=package.manifest.version,
                        content_digest=package.content_digest,
                        binding_message_id=message_id,
                    ),
                )
            )
        if not (upgrades or releases):
            return None
        return RunBuiltinPluginUpgrade(
            run_id=run.invocation.run_id,
            upgrades=tuple(upgrades),
            releases=tuple(releases),
        )

    def _configuration(
        self,
        configured: ContextPluginConfiguration,
        context_id: ContextId,
        package: PluginPackageRegistration,
        message_id: MessageId,
    ) -> ContextPluginConfiguration:
        self._require_accepted(configured.config, context_id, package)
        return configured.model_copy(
            update={
                "config": configured.config.model_copy(
                    update={"content_digest": package.content_digest}
                ),
                "configuration_message_id": message_id,
            }
        )

    def _require_accepted(
        self,
        config: ValidatedPluginConfig,
        context_id: ContextId,
        package: PluginPackageRegistration,
    ) -> None:
        name = package.manifest.name
        try:
            values = validate_plugin_config_payload(
                config.values, plugin_name=name, scope="Builtin re-pin"
            )
            owner = PluginInstanceKey(
                owner_kind=OwnerScopeKind.INSTANCE,
                owner_id=INSTANCE_OWNER_ID,
                name=name,
                plugin_version=package.manifest.version,
            ).registry_key
            normalized = normalize_plugin_configuration(
                self._registry, package, dict(values), provider_owner=owner
            )
            if normalized.credentials or canonical_json(
                normalized.payload
            ) != canonical_json(values):
                raise _ConfigurationNotRetained(name)
            require_removable_plugin_entries(
                config.removals,
                inheritance_units=self._registry.plugin_config_inheritance_units(name),
                local_values=values,
                owner_kind=OwnerScopeKind.CONTEXT,
                owner_id=context_id,
                name=name,
            )
        except (ValueError, LookupError) as error:
            raise _ConfigurationNotRetained(name) from error


def _inherits_repin(
    parent_id: ContextId | None,
    name: PluginName,
    previous_digest: PluginContentDigest,
    package: PluginPackageRegistration,
    owners: dict[ContextId, ContextBuiltinSnapshot],
) -> bool:
    while parent_id is not None:
        owner = owners.get(parent_id)
        if owner is None:
            return False
        if name in owner.disabled_plugins:
            return False
        binding = next(
            (item for item in owner.bindings if item.name == name),
            None,
        )
        if binding is not None:
            return (
                binding.content_digest == package.content_digest
                and binding.version == package.manifest.version
                and any(
                    pin.name == name and pin.content_digest == previous_digest
                    for pin in owner.definition_pins
                )
            )
        parent_id = owner.metadata.parent_context_id
    return False
