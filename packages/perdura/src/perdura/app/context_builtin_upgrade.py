"""Host start re-pins every Context's local Builtin bindings to the shipped ones.

A local binding nothing in the running Host answers -- a Builtin it no longer
ships or a Catalog package it refuses -- is released in the same fact.

Builtins are part of the running Host. Their digest is the digest of their
source, so a source update changes it without a version change. Before any
Context owner opens, each Context with changed Builtin pins or configuration
commits one native `context.upgrade_builtin_plugins` Command. The same Command
gives each unfinished Run and the unfinished Inference the shipped Builtins;
their other Plugins keep their exact packages.
The change of execution identity is a canonical fact; history is unchanged.

A configuration the shipped Builtin does not accept stays stored under the
content it was saved for. It is in effect nowhere until a person configures the
Plugin again or a later release accepts it.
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
    OwnerScopeKind,
    PluginBinding,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.configuration import (
    instance_config_provider_owner,
    plugin_configuration_refusal,
    require_removable_plugin_entries,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.models import (
    ContextDefinitionPin,
    ContextMetadata,
    ContextPluginConfiguration,
)
from perdura.kernel.context.plugin_commands import (
    ContextBuiltinPluginUpgrade,
    InferenceBuiltinPluginUpgrade,
    RunBuiltinPluginUpgrade,
    RunBuiltinReplacement,
    UpgradeContextBuiltinPlugins,
)
from perdura.kernel.context.resolution import ResolvedContext, with_builtin_bindings
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.plugins import InstancePluginState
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

UPGRADE_CONTEXT_BUILTIN_PLUGINS = CommandName("context.upgrade_builtin_plugins")


@dataclass(frozen=True)
class UnfinishedInference:
    """A queued Inference as its store holds it: no view is built for it."""

    admission: InferenceAdmission
    configuration: ResolvedContext


@dataclass(frozen=True, slots=True)
class ContextBuiltinSnapshot:
    metadata: ContextMetadata
    log_position: LogPosition
    bindings: tuple[PluginBinding, ...]
    configurations: tuple[ContextPluginConfiguration, ...]
    disabled_plugins: tuple[PluginName, ...]
    definition_pins: tuple[ContextDefinitionPin, ...]
    unfinished_runs: tuple[RunRecord, ...]
    unfinished_inference: UnfinishedInference | None = None


class ContextBuiltinRepinRuntime(Protocol):
    async def read_builtin_snapshot(
        self, context_id: ContextId
    ) -> ContextBuiltinSnapshot: ...
    async def repin_builtins(
        self, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...


class RuntimeDiagnosticSink(Protocol):
    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None: ...


class _ConfigurationNotAccepted(ValueError):
    """Why the shipped Builtin does not accept a saved configuration."""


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
            try:
                state = await self._runtime.read_builtin_snapshot(context_id)
            except ContextRuntimeUnavailableError:
                # Only this Context is unavailable, and its owner's refusal
                # carries the cause.
                continue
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
        refused: dict[PluginName, str] = {}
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
            if package is None:
                continue
            original = configured.get(binding.name)
            configuration = None
            if (
                original is not None
                and original.config.content_digest != package.content_digest
                and not _saved_for_a_package(original, catalog)
            ):
                try:
                    configuration = self._configuration(
                        original, context_id, package, message_id
                    )
                except _ConfigurationNotAccepted as refusal:
                    refused[binding.name] = str(refusal)
            if (binding.version, binding.content_digest) == (
                package.manifest.version,
                package.content_digest,
            ):
                if configuration is not None:
                    inherited_configurations.append(configuration)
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
                    refusal=refused.get(binding.name),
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
            except _ConfigurationNotAccepted as refusal:
                refused[name] = str(refusal)
        runs = tuple(
            upgrade
            for run in state.unfinished_runs
            if (upgrade := self._run_upgrade(run, shipped, message_id, refused))
            is not None
        )
        inference = (
            None
            if state.unfinished_inference is None
            else self._inference_upgrade(
                state.unfinished_inference, context_id, shipped, message_id, refused
            )
        )
        if refused:
            # The Context works without this configuration. Only a person can
            # decide how to configure the shipped Builtin again.
            self._diagnostics.publish(
                RuntimeDiagnosticDraft(
                    severity=RuntimeDiagnosticSeverity.WARNING,
                    code=RuntimeDiagnosticCode.CONTEXT_BUILTIN_PIN_RETAINED,
                    occurred_at=float(self._clock()),
                    context_id=context_id,
                    summary=(
                        "The shipped Plugin does not accept its saved "
                        "configuration; the values are kept and it needs "
                        "configuration: "
                        + "; ".join(
                            f"{name}: {cause}" for name, cause in refused.items()
                        )
                    ),
                )
            )
        if not (upgrades or releases or inherited_configurations or runs or inference):
            return state
        payload = UpgradeContextBuiltinPlugins(
            context_id=context_id,
            expected_revision=state.metadata.revision,
            expected_log_position=int(state.log_position),
            upgrades=tuple(upgrades),
            releases=tuple(releases),
            inherited_configurations=tuple(inherited_configurations),
            runs=runs,
            inference=inference,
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
            "plugins={} inherited_configurations={} released={} runs={} "
            "inference={}",
            context_id,
            [str(item.old_binding.name) for item in upgrades],
            [str(item.name) for item in inherited_configurations],
            [str(item.name) for item in releases],
            [str(item.run_id) for item in runs],
            None if inference is None else str(inference.inference_id),
        )
        return await self._runtime.read_builtin_snapshot(context_id)

    def _run_upgrade(
        self,
        run: RunRecord,
        shipped: dict[PluginName, PluginPackageRegistration],
        message_id: MessageId,
        refused: dict[PluginName, str],
    ) -> RunBuiltinPluginUpgrade | None:
        """The shipped Builtins one unfinished Run goes on with."""

        upgrades, releases = self._unfinished_builtins(
            run.configuration,
            run.invocation.context_id,
            frozenset(pin.plugin_name for pin in run.execution_skills),
            shipped,
            message_id,
            refused,
        )
        if not (upgrades or releases):
            return None
        return RunBuiltinPluginUpgrade(
            run_id=run.invocation.run_id, upgrades=upgrades, releases=releases
        )

    def _inference_upgrade(
        self,
        inference: UnfinishedInference,
        context_id: ContextId,
        shipped: dict[PluginName, PluginPackageRegistration],
        message_id: MessageId,
        refused: dict[PluginName, str],
    ) -> InferenceBuiltinPluginUpgrade | None:
        """The shipped Builtins the unfinished Inference goes on with."""

        admission = inference.admission
        upgrades, releases = self._unfinished_builtins(
            inference.configuration,
            context_id,
            frozenset(pin.plugin_name for pin in admission.effective_skills),
            shipped,
            message_id,
            refused,
        )
        if not (upgrades or releases):
            return None
        return InferenceBuiltinPluginUpgrade(
            inference_id=admission.origin.operation_id,
            upgrades=upgrades,
            releases=releases,
        )

    def _unfinished_builtins(
        self,
        configuration: ResolvedContext,
        context_id: ContextId,
        used_skills: frozenset[PluginName],
        shipped: dict[PluginName, PluginPackageRegistration],
        message_id: MessageId,
        refused: dict[PluginName, str],
    ) -> tuple[tuple[RunBuiltinReplacement, ...], tuple[PluginBinding, ...]]:
        """The Builtin replacements and releases of an unfinished execution.

        A Builtin that does not accept the saved configuration, or whose Skill
        the execution uses and the Host no longer ships, keeps its old pin. The
        execution then ends with that cause when it starts.
        """

        catalog = self._catalog.state.plugins
        stored = {item.name for item in (*catalog.packages, *catalog.refused_packages)}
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
                        (context_id, item.config)
                        for item in configuration.instance_configurations
                        if item.name == binding.name
                    ),
                ):
                    if config.content_digest == binding.content_digest:
                        self._require_accepted(config, owner_id, package)
            except _ConfigurationNotAccepted as refusal:
                refused[binding.name] = str(refusal)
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
        return tuple(upgrades), tuple(releases)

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
        refusal = plugin_configuration_refusal(
            self._registry,
            package,
            config,
            provider_owner=instance_config_provider_owner(
                self._registry, name, package.manifest.version
            ),
        )
        if refusal is not None:
            raise _ConfigurationNotAccepted(refusal)
        try:
            values = validate_plugin_config_payload(
                config.values, plugin_name=name, scope="Builtin re-pin"
            )
            require_removable_plugin_entries(
                config.removals,
                inheritance_units=self._registry.plugin_config_inheritance_units(name),
                local_values=values,
                owner_kind=OwnerScopeKind.CONTEXT,
                owner_id=context_id,
                name=name,
            )
        except (ValueError, LookupError) as error:
            raise _ConfigurationNotAccepted(str(error)) from error


def settled_run_configuration(
    run: RunRecord, *, registry: PluginRegistry, catalog: InstancePluginState
) -> ResolvedContext:
    """What a settled Run ran with, over the Builtins this Host ships.

    Its Handles, its deliveries and its configuration stay readable after a
    release, while the stored Run keeps what it was admitted with. A saved value
    the shipped Builtin does not accept is not in effect, as in its Context.
    """

    shipped = {item.manifest.name: item for item in registry.list_plugin_packages()}
    stored = {item.name for item in (*catalog.packages, *catalog.refused_packages)}
    configuration = run.configuration
    replacements: dict[PluginBinding, PluginBinding] = {}
    released: set[PluginName] = set()
    for selected in configuration.plugins:
        binding = selected.binding
        if binding is None:
            continue
        package = shipped.get(binding.name)
        if package is None:
            if binding.name not in stored:
                released.add(binding.name)
        elif (binding.version, binding.content_digest) != (
            package.manifest.version,
            package.content_digest,
        ):
            replacements[binding] = binding.model_copy(
                update={
                    "version": package.manifest.version,
                    "content_digest": package.content_digest,
                }
            )
    if not (replacements or released):
        return configuration
    digests = {item.name: item.content_digest for item in replacements}
    saved = (
        *configuration.instance_configurations,
        *(
            item
            for scope in configuration.configuration_scopes
            for item in scope.configurations
        ),
    )
    refused = frozenset(
        item.name
        for item in saved
        if digests.get(item.name) == item.config.content_digest
        and plugin_configuration_refusal(
            registry,
            shipped[item.name],
            item.config,
            provider_owner=instance_config_provider_owner(
                registry, item.name, shipped[item.name].manifest.version
            ),
        )
        is not None
    )
    return with_builtin_bindings(
        configuration,
        replacements=replacements,
        released=frozenset(released),
        refused=refused,
    )


def _saved_for_a_package(
    configured: ContextPluginConfiguration, catalog: InstancePluginState
) -> bool:
    """Whether an installed package, not a Builtin, was configured with this."""

    return any(
        item.name == configured.name
        and item.content_digest == configured.config.content_digest
        for item in catalog.packages
    )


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
