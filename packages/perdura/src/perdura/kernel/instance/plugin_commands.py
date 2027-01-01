"""Pure Instance Plugin Catalog and binding Commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import (
    InstancePluginActivation,
    InstancePluginConfiguration,
    InstancePluginSelection,
    RefusedInstancePluginConfiguration,
    validate_plugin_namespace_segment,
)
from perdura.kernel.instance.resources import (
    register_instance_resource,
    remove_instance_resource,
)

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction


from perdura.abi.plugin.activation_diagnostics import PluginActivationDiagnostic
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmission
from perdura.abi.plugin.manifest import PluginManifest
from perdura.kernel.instance.plugin_messages import (
    INSTANCE_PLUGIN_ACTIVATED,
    INSTANCE_PLUGIN_ACTIVATION_FAILED,
    INSTANCE_PLUGIN_ADMITTED,
    INSTANCE_PLUGIN_BOUND,
    INSTANCE_PLUGIN_CONFIGURED,
    INSTANCE_PLUGIN_REMOVED,
    INSTANCE_PLUGIN_SELECTED,
    INSTANCE_PLUGIN_UNBOUND,
    InstancePluginActivated,
    InstancePluginActivationFailed,
    InstancePluginAdmitted,
    InstancePluginBound,
    InstancePluginConfigured,
    InstancePluginRemoved,
    InstancePluginSelected,
    InstancePluginUnbound,
    RetainedPluginConfiguration,
)
from perdura.kernel.instance.plugins import (
    InstancePluginSelectionSlot,
)
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict

ADMIT_INSTANCE_PLUGIN = CommandName("instance.admit_plugin")
REMOVE_INSTANCE_PLUGIN = CommandName("instance.remove_plugin")
BIND_INSTANCE_PLUGIN = CommandName("instance.bind_plugin")
UNBIND_INSTANCE_PLUGIN = CommandName("instance.unbind_plugin")
CONFIGURE_INSTANCE_PLUGIN = CommandName("instance.configure_plugin")
SELECT_INSTANCE_PLUGIN = CommandName("instance.select_plugin")
ACTIVATE_INSTANCE_PLUGIN = CommandName("instance.activate_plugin")
FAIL_INSTANCE_PLUGIN_ACTIVATION = CommandName("instance.fail_plugin_activation")


class AdmitInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    package: ResourceRecord
    manifest: PluginManifest
    message_id: MessageId
    resource_message_id: MessageId
    occurred_at: OccurredAt
    # Retained admission provenance; the Catalog is shared across Jobs.
    admitted_for: ContextId | None


class RemoveInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    version: PluginVersion
    message_id: MessageId
    resource_message_id: MessageId
    occurred_at: OccurredAt


class BindInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    # Only a release that changes a Builtin carries its configuration over.
    configuration: RetainedPluginConfiguration | None = None
    message_id: MessageId
    occurred_at: OccurredAt


class UnbindInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    message_id: MessageId
    occurred_at: OccurredAt


class ConfigureInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    config: ValidatedPluginConfig
    credential_admissions: tuple[MessagingCredentialAdmission, ...] = ()
    message_id: MessageId
    occurred_at: OccurredAt


class SelectInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    slot: InstancePluginSelectionSlot
    name: PluginName
    message_id: MessageId
    occurred_at: OccurredAt


class ActivateInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    target: PluginActivationTarget
    message_id: MessageId
    occurred_at: OccurredAt


class FailInstancePluginActivation(ActivateInstancePlugin):
    diagnostic: PluginActivationDiagnostic


_SOURCE = "actor:backend:plugins"


class InstancePluginTransitionError(ValueError):
    pass


def admit_instance_plugin(tx: InstanceTransaction, data: AdmitInstancePlugin) -> None:
    """Hold one package in the Catalog, with the Resource its bytes are kept in.

    An exact package that is already held changes nothing.
    """

    if not tx.verify_resource(data.package):
        raise ValueError(
            "instance.admit_plugin requires verified package bytes; "
            f"package_id={data.package.resource_id!r}"
        )
    plugins = tx.rows.plugins
    if plugins.refused_package(data.name, data.version) is not None:
        raise InstancePluginTransitionError(
            "instance.plugin_admitted identity is held by a refused package; "
            "remove it first; "
            f"name={data.name!r} version={data.version!r}"
        )
    existing = plugins.package(data.name, data.version)
    if existing is not None:
        if existing.content_digest == data.content_digest:
            return
        raise InstancePluginTransitionError(
            "instance.plugin_admitted immutable version conflict; "
            f"name={data.name!r} version={data.version!r} "
            f"existing_digest={existing.content_digest!r} "
            f"received_digest={data.content_digest!r}"
        )
    admitted = InstancePluginAdmitted(
        name=data.name,
        version=data.version,
        content_digest=data.content_digest,
        package_id=data.package.resource_id,
        manifest=data.manifest.model_dump(mode="json", by_alias=True),
        admitted_for=data.admitted_for,
    )
    tx.put(
        PluginCatalogPackage(
            name=data.name,
            version=data.version,
            content_digest=data.content_digest,
            package_id=data.package.resource_id,
            manifest=data.manifest,
            admission_message_id=data.message_id,
            admitted_for=data.admitted_for,
        )
    )
    register_instance_resource(tx, data.package, message_id=data.resource_message_id)
    tx.fact(INSTANCE_PLUGIN_ADMITTED, admitted, component=_SOURCE)


def remove_instance_plugin(tx: InstanceTransaction, data: RemoveInstancePlugin) -> None:
    """Remove one unreferenced package and the Resource that held its bytes.

    Nothing can bind or depend on a package the running build rejects.
    """

    plugins = tx.rows.plugins
    refused = plugins.refused_package(data.name, data.version)
    package = refused or plugins.package(data.name, data.version)
    if package is None:
        raise ValueError(
            "Plugin Catalog removal target is absent; "
            f"name={data.name!r} version={data.version!r}"
        )
    if refused is None:
        binding = plugins.binding(data.name)
        bound = binding is not None and binding.version == data.version
        dependents = tuple(
            candidate.name
            for candidate in plugins.packages
            if any(
                dependency.name == data.name
                for dependency in candidate.manifest.plugin_dependencies
            )
        )
        if bound or dependents:
            raise InstancePluginTransitionError(
                "instance.plugin_removed package is referenced; "
                f"name={data.name!r} version={data.version!r} "
                f"backend_binding={bound!r} dependents={dependents!r}"
            )
    tx.delete(package)
    tx.fact(
        INSTANCE_PLUGIN_REMOVED,
        InstancePluginRemoved(name=data.name, version=data.version),
        component=_SOURCE,
    )
    remove_instance_resource(
        tx, package.package_id, message_id=data.resource_message_id
    )


def bind_instance_plugin(tx: InstanceTransaction, data: BindInstancePlugin) -> None:
    """Bind one package, and settle what happens to its saved configuration.

    A saved configuration goes on with the same content, or with new Builtin
    content that names it; the message that configured it stays its authority.
    """

    validate_plugin_namespace_segment(data.name)
    plugins = tx.rows.plugins
    package = plugins.package(data.name, data.version)
    if package is not None and package.content_digest != data.content_digest:
        raise InstancePluginTransitionError(
            "instance.plugin_bound digest does not match Catalog package; "
            f"name={data.name!r} version={data.version!r}"
        )
    retained = data.configuration
    if retained is not None:
        previous = plugins.binding(data.name)
        if previous is None or any(
            plugins.holds_package(data.name, version)
            for version in (previous.version, data.version)
        ):
            raise ValueError(
                "instance.bind_plugin keeps a configuration only between two contents "
                f"of one Builtin; name={data.name!r} version={data.version!r}"
            )
    tx.put(
        PluginBinding(
            name=data.name,
            version=data.version,
            content_digest=data.content_digest,
            binding_message_id=data.message_id,
        )
    )
    saved = plugins.stored_configuration(data.name)
    if saved is None:
        pass
    elif retained is not None and retained.refusal is not None:
        tx.put(
            RefusedInstancePluginConfiguration(
                name=saved.name,
                config=saved.config,
                credential_admissions=saved.credential_admissions,
                configuration_message_id=saved.configuration_message_id,
                refusal=retained.refusal,
            )
        )
    elif retained is not None or saved.config.content_digest == data.content_digest:
        tx.put(
            InstancePluginConfiguration(
                name=saved.name,
                config=saved.config.model_copy(
                    update={"content_digest": data.content_digest}
                ),
                credential_admissions=saved.credential_admissions,
                configuration_message_id=saved.configuration_message_id,
            )
        )
    else:
        tx.delete(saved)
    tx.fact(
        INSTANCE_PLUGIN_BOUND,
        InstancePluginBound(
            name=data.name,
            version=data.version,
            content_digest=data.content_digest,
            configuration=retained,
        ),
        component=_SOURCE,
    )


def unbind_instance_plugin(tx: InstanceTransaction, data: UnbindInstancePlugin) -> None:
    plugins = tx.rows.plugins
    binding = plugins.binding(data.name)
    if binding is None:
        raise InstancePluginTransitionError(
            f"instance.plugin_unbound Plugin is not bound; name={data.name!r}"
        )
    if any(selection.name == data.name for selection in plugins.selections):
        raise InstancePluginTransitionError(
            f"instance.plugin_unbound Plugin remains selected; name={data.name!r}"
        )
    tx.delete(binding, plugins.stored_configuration(data.name))
    tx.fact(
        INSTANCE_PLUGIN_UNBOUND,
        InstancePluginUnbound(name=data.name),
        component=_SOURCE,
    )


def configure_instance_plugin(
    tx: InstanceTransaction, data: ConfigureInstancePlugin
) -> None:
    binding = tx.rows.plugins.binding(data.name)
    if binding is None or data.config.content_digest != binding.content_digest:
        raise InstancePluginTransitionError(
            "instance.plugin_configured config does not match exact binding; "
            f"name={data.name!r}"
        )
    tx.put(
        InstancePluginConfiguration(
            name=data.name,
            config=data.config,
            credential_admissions=data.credential_admissions,
            configuration_message_id=data.message_id,
        )
    )
    tx.fact(
        INSTANCE_PLUGIN_CONFIGURED,
        InstancePluginConfigured(
            name=data.name,
            config=data.config,
            credential_admissions=data.credential_admissions,
        ),
        component=_SOURCE,
    )


def select_instance_plugin(tx: InstanceTransaction, data: SelectInstancePlugin) -> None:
    if tx.rows.plugins.binding(data.name) is None:
        raise InstancePluginTransitionError(
            f"instance.plugin_selected Plugin must be bound; name={data.name!r}"
        )
    tx.put(
        InstancePluginSelection(
            slot=data.slot, name=data.name, selection_message_id=data.message_id
        )
    )
    tx.fact(
        INSTANCE_PLUGIN_SELECTED,
        InstancePluginSelected(slot=data.slot, name=data.name),
        component=_SOURCE,
    )


def activate_instance_plugin(
    tx: InstanceTransaction, data: ActivateInstancePlugin
) -> None:
    if _record_activation(tx, data, PluginActivationPhase.ACTIVE, None):
        tx.fact(
            INSTANCE_PLUGIN_ACTIVATED,
            InstancePluginActivated(name=data.name, target=data.target),
            component=_SOURCE,
        )


def fail_instance_plugin_activation(
    tx: InstanceTransaction, data: FailInstancePluginActivation
) -> None:
    if _record_activation(tx, data, PluginActivationPhase.FAILED, data.diagnostic):
        tx.fact(
            INSTANCE_PLUGIN_ACTIVATION_FAILED,
            InstancePluginActivationFailed(
                name=data.name, target=data.target, diagnostic=data.diagnostic
            ),
            component=_SOURCE,
        )


def _record_activation(
    tx: InstanceTransaction,
    data: ActivateInstancePlugin,
    phase: PluginActivationPhase,
    diagnostic: PluginActivationDiagnostic | None,
) -> bool:
    """Write the activation outcome; False when it already says exactly this."""

    plugins = tx.rows.plugins
    target = plugins.activation_target(data.name)
    if target != data.target:
        raise ValueError(
            "instance.plugin_commands: stale activation target; "
            f"name={data.name!r} expected={target!r} actual={data.target!r}"
        )
    held = plugins.activation(data.name)
    if held is not None and (held.target, held.phase, held.diagnostic) == (
        data.target,
        phase,
        diagnostic,
    ):
        return False
    tx.put(
        InstancePluginActivation(
            name=data.name,
            activation=PluginActivationRecord(
                target=data.target,
                phase=phase,
                outcome_message_id=data.message_id,
                diagnostic=diagnostic,
            ),
        )
    )
    return True


__all__ = [
    "ACTIVATE_INSTANCE_PLUGIN",
    "ADMIT_INSTANCE_PLUGIN",
    "BIND_INSTANCE_PLUGIN",
    "CONFIGURE_INSTANCE_PLUGIN",
    "FAIL_INSTANCE_PLUGIN_ACTIVATION",
    "REMOVE_INSTANCE_PLUGIN",
    "SELECT_INSTANCE_PLUGIN",
    "UNBIND_INSTANCE_PLUGIN",
    "ActivateInstancePlugin",
    "AdmitInstancePlugin",
    "BindInstancePlugin",
    "ConfigureInstancePlugin",
    "FailInstancePluginActivation",
    "InstancePluginTransitionError",
    "RemoveInstancePlugin",
    "SelectInstancePlugin",
    "UnbindInstancePlugin",
    "activate_instance_plugin",
    "admit_instance_plugin",
    "bind_instance_plugin",
    "configure_instance_plugin",
    "fail_instance_plugin_activation",
    "remove_instance_plugin",
    "select_instance_plugin",
    "unbind_instance_plugin",
]
