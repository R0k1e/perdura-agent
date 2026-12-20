"""Plugin activation application authority."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, Protocol

from loguru import logger
from perdura.abi.json import JsonObject
from perdura.abi.plugin.catalog import (
    PluginActivationResult,
    PluginDeactivationResult,
    PluginMutationState,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.application_boundary import (
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.plugin.catalog import (
    PluginCatalogRuntime,
    ResolvedCatalogPackage,
    _retired_builtin_binding_names,
    require_catalog_package_in,
)
from perdura.app.plugin.configuration import (
    instance_config_provider_owner,
    plugin_configuration_refusal,
)
from perdura.app.plugin.disable_policy import require_instance_deactivate_allowed
from perdura.app.plugin_host.validation.model import PluginAppProfileRefused
from perdura.kernel.instance.plugin_commands import (
    BIND_INSTANCE_PLUGIN,
    UNBIND_INSTANCE_PLUGIN,
    BindInstancePlugin,
    UnbindInstancePlugin,
)
from perdura.kernel.instance.plugin_messages import RetainedPluginConfiguration
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PluginName, PluginVersion
from returns.result import Result

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


class PluginRuntimeLifecycle(Protocol):
    async def prepare_activation(
        self, *, name: PluginName
    ) -> PluginActivationRecord: ...

    async def deactivate(self, *, name: PluginName, version: str) -> None: ...


class PluginActivationFailedError(ValueError):
    """Raised when `agent_activate` observes a `FAILED` activation record.

    ``str(error)`` is the developer-log sentence (MBX-011): it names the
    activation message id for correlation and the diagnostic's plain
    ``agent_sentence`` -- never a repr of the recorded
    `PluginActivationDiagnostic` model, which would leak its internal enum
    and exception-type fields verbatim to whatever surface reads this
    exception's own text.
    """

    def __init__(self, record: PluginActivationRecord) -> None:
        if record.phase is not PluginActivationPhase.FAILED:
            raise ValueError(
                "PluginActivationFailedError requires a failed activation record"
            )
        self.record = record
        diagnostic_sentence = (
            record.diagnostic.agent_sentence
            if record.diagnostic is not None
            else "no diagnostic was recorded for this activation failure"
        )
        super().__init__(
            "Plugin activation failed; "
            f"activation_message_id={record.outcome_message_id!r}; "
            f"{diagnostic_sentence}"
        )


def plugin_activation_failure_details(
    error: PluginActivationFailedError,
) -> JsonObject:
    """Project the recorded activation diagnostic for every failure surface."""

    record = error.record
    diagnostic = record.diagnostic
    if diagnostic is None:
        return {
            "activation_message_id": str(record.outcome_message_id),
            "phase": "unknown",
            "exception_type": "UnknownPluginActivationFailure",
        }
    return {
        "activation_message_id": str(record.outcome_message_id),
        "phase": diagnostic.phase.value,
        "exception_type": diagnostic.exception_type,
        "message": diagnostic.developer.summary,
        "agent_sentence": diagnostic.agent_sentence,
    }


async def reconcile_builtin_bindings(
    self: PluginUseCases, runtime: PluginCatalogRuntime
) -> None:
    """Converge every Built-in Instance binding before Job admission resumes.

    A Builtin's content is part of the running Host, so a release changes it
    without anyone choosing to. What a person configured for it goes on with
    the shipped content, or is kept with the reason that content refuses it.
    """

    catalog = self.catalog_packages(runtime)
    builtin_packages = tuple(
        require_catalog_package_in(
            catalog,
            registration.manifest.name,
            registration.manifest.version,
        )
        for registration in self._registry.list_plugin_packages()
    )
    for package in builtin_packages:
        self.require_satisfied_dependencies(
            catalog,
            package.manifest,
            operation="plugin.reconcile_builtin_bindings",
        )
    for package in builtin_packages:
        await _bind_instance_package(
            self,
            runtime,
            package=package,
            idempotency_key=_builtin_bind_key(runtime, package.name),
            configuration=_retained_builtin_configuration(self, runtime, package),
        )
    for name in _retired_builtin_binding_names(runtime, catalog):
        await _unbind_instance_package(
            self,
            runtime,
            name=name,
            idempotency_key=IdempotencyKey(f"bootstrap:unbind-builtin:{name}"),
        )


def _builtin_bind_key(
    runtime: PluginCatalogRuntime, name: PluginName
) -> IdempotencyKey:
    """One key per replaced binding: going back to earlier content binds again."""

    previous = runtime.state.plugins.binding(name)
    replaced = "" if previous is None else f":{previous.binding_message_id}"
    return IdempotencyKey(f"bootstrap:bind-builtin:{name}{replaced}")


def _retained_builtin_configuration(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    package: ResolvedCatalogPackage,
) -> RetainedPluginConfiguration | None:
    """Whether the shipped Builtin goes on with the configuration saved for it.

    A name an admitted package held keeps nothing: that configuration was set
    for other code.
    """

    plugins = runtime.state.plugins
    previous = plugins.binding(package.name)
    saved = plugins.stored_configuration(package.name)
    if (
        previous is None
        or saved is None
        or previous.content_digest == package.content_digest
        or plugins.holds_package(package.name, previous.version)
    ):
        return None
    refusal = plugin_configuration_refusal(
        self._registry,
        package,
        saved.config,
        provider_owner=instance_config_provider_owner(
            self._registry, package.name, package.version
        ),
    )
    if refusal is not None:
        logger.warning(
            "[plugin-upgrade] The shipped Plugin does not accept its saved "
            "configuration; the values are kept and it needs configuration; "
            "name={!r} cause={!r}",
            package.name,
            refusal,
        )
    return RetainedPluginConfiguration(refusal=refusal)


async def dashboard_activate(
    self: PluginUseCases,
    context: MutationCallContext,
    runtime: PluginCatalogRuntime,
    *,
    name: str,
    version: str,
) -> Result[PluginActivationResult, BoundaryError]:
    async def operation() -> PluginActivationResult:
        return PluginActivationResult.model_validate(
            await _activate_instance(
                self,
                runtime,
                name=PluginName(name),
                version=PluginVersion(version),
                idempotency_key=context.idempotency_key,
            )
        )

    return await boundary_result(operation)


async def dashboard_deactivate(
    self: PluginUseCases,
    context: MutationCallContext,
    runtime: PluginCatalogRuntime,
    *,
    name: str,
) -> Result[PluginDeactivationResult, BoundaryError]:
    async def operation() -> PluginDeactivationResult:
        return await deactivate_instance(
            self,
            runtime,
            name=PluginName(name),
            idempotency_key=context.idempotency_key,
        )

    return await boundary_result(operation)


async def deactivate_instance(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    name: PluginName,
    idempotency_key: IdempotencyKey,
) -> PluginDeactivationResult:
    """Unbind a package at Instance scope; refused while another binding needs it."""

    binding = runtime.state.plugins.binding(name)
    require_instance_deactivate_allowed(
        self.catalog_packages(runtime),
        name,
        ((held.name, held.version) for held in runtime.state.plugins.bindings),
    )
    await _unbind_instance_package(
        self, runtime, name=name, idempotency_key=idempotency_key
    )
    await self._runtime_lifecycle.deactivate(
        name=name,
        version="absent" if binding is None else str(binding.version),
    )
    return PluginDeactivationResult(
        name=name,
        scope=OwnerScopeKind.INSTANCE,
        status=PluginMutationState.INACTIVE,
    )


async def _activate_instance(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    name: PluginName,
    version: PluginVersion,
    idempotency_key: IdempotencyKey,
) -> JsonObject:
    catalog = self.catalog_packages(runtime)
    package = require_catalog_package_in(catalog, name, version)
    self.require_satisfied_dependencies(
        catalog, package.manifest, operation="instance.bind_plugin"
    )
    for dependency in package.manifest.plugin_dependencies:
        binding = runtime.state.plugins.binding(dependency.name)
        if not dependency.optional and (
            binding is None or binding.version != dependency.version
        ):
            raise ValueError(
                f"Instance Plugin dependency is not bound: {dependency.name}"
            )
    await _bind_instance_package(
        self, runtime, package=package, idempotency_key=idempotency_key
    )
    activation = await self._runtime_lifecycle.prepare_activation(name=name)
    if activation.phase is PluginActivationPhase.FAILED:
        diagnostic = activation.diagnostic
        if (
            diagnostic is not None
            and diagnostic.exception_type == PluginAppProfileRefused.__name__
        ):
            raise PluginAppProfileRefused(diagnostic.agent_sentence)
        raise PluginActivationFailedError(activation)
    return {
        "name": name,
        "version": version,
        "scope": OwnerScopeKind.INSTANCE.value,
        "status": PluginMutationState.ACTIVE.value,
        "activation_message_id": activation.outcome_message_id,
    }


async def _bind_instance_package(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    package: ResolvedCatalogPackage,
    idempotency_key: IdempotencyKey,
    configuration: RetainedPluginConfiguration | None = None,
) -> None:
    binding = runtime.state.plugins.binding(package.name)
    if binding is not None and (
        binding.version,
        binding.content_digest,
    ) == (package.version, package.content_digest):
        return
    command_id = derive_ingress_command_id(
        IdempotencyKey(
            sha256(
                f"{idempotency_key}\x00content-digest:{package.content_digest}".encode()
            ).hexdigest()
        ),
        BIND_INSTANCE_PLUGIN,
    )
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=BIND_INSTANCE_PLUGIN,
            data=BindInstancePlugin(
                name=package.name,
                version=package.version,
                content_digest=package.content_digest,
                configuration=configuration,
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
            ),
        )
    )


async def _unbind_instance_package(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    name: PluginName,
    idempotency_key: IdempotencyKey,
) -> None:
    command_id = derive_ingress_command_id(idempotency_key, UNBIND_INSTANCE_PLUGIN)
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=UNBIND_INSTANCE_PLUGIN,
            data=UnbindInstancePlugin(
                name=name,
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
            ),
        )
    )


async def activate_instance(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    name: PluginName,
    version: PluginVersion,
    idempotency_key: IdempotencyKey,
) -> None:
    await _activate_instance(
        self, runtime, name=name, version=version, idempotency_key=idempotency_key
    )
