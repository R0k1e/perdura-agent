"""Canonical Messages for the Instance Plugin Catalog and bindings."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.notice.message import (
    INTERNAL_REVALIDATION_CONTEXT,
    ExternalProtocolData,
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.activation_diagnostics import PluginActivationDiagnostic
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmission
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_catalog import (
    PluginCatalogPackage,
    RefusedPluginCatalogPackage,
)
from perdura.kernel.instance.plugins import (
    InstancePluginActivation,
    InstancePluginConfiguration,
    InstancePluginSelection,
    InstancePluginSelectionSlot,
    InstancePluginState,
    RefusedInstancePluginConfiguration,
    validate_plugin_namespace_segment,
)
from perdura.kernel.messaging.definition_publication_names import INSTANCE_PLUGIN_BOUND
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    JsonValue,
    ValidationError,
    model_validator,
)

INSTANCE_PLUGIN_ADMITTED = parse_message_name("instance.plugin_admitted")
INSTANCE_PLUGIN_REMOVED = parse_message_name("instance.plugin_removed")
INSTANCE_PLUGIN_UNBOUND = parse_message_name("instance.plugin_unbound")
INSTANCE_PLUGIN_CONFIGURED = parse_message_name("instance.plugin_configured")
INSTANCE_PLUGIN_SELECTED = parse_message_name("instance.plugin_selected")
INSTANCE_PLUGIN_ACTIVATED = parse_message_name("instance.plugin_activated")
INSTANCE_PLUGIN_ACTIVATION_FAILED = parse_message_name(
    "instance.plugin_activation_failed"
)


class InstancePluginAdmitted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    package_id: ResourceId
    # The manifest exactly as admitted: portable Agent Plugins JSON. One the
    # running build rejects admits a refused package (PLUGIN-PACKAGE-REFUSAL-001).
    manifest: Annotated[JsonValue, ExternalProtocolData(protocol="plugin.manifest")]
    # Retained admission provenance. Live Catalog visibility and binding scope
    # do not derive authorization from this historical field.
    admitted_for: ContextId | None

    @model_validator(mode="after")
    def _validate_identity(self) -> InstancePluginAdmitted:
        manifest = self.accepted_manifest()
        if manifest is not None and (
            manifest.name != self.name or manifest.version != self.version
        ):
            raise ValueError(
                "InstancePluginAdmitted manifest identity mismatch; "
                f"name={self.name!r} version={self.version!r}"
            )
        return self

    def accepted_manifest(self) -> PluginManifest | None:
        """The manifest under the running build's model, or None if it rejects it."""

        try:
            return PluginManifest.model_validate(
                self.manifest, context=INTERNAL_REVALIDATION_CONTEXT
            )
        except ValidationError:
            return None


class InstancePluginRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion


class RetainedPluginConfiguration(BaseModel):
    """The saved configuration goes on with the newly bound Builtin content.

    `refusal` is why that content does not accept it. The values are kept then,
    and nothing runs with them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    refusal: str | None = None


class InstancePluginBound(BaseModel):
    """One package bound at the Instance.

    Without `configuration`, a configuration saved for other content is removed:
    an admitted package never inherits what was set for another one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    configuration: RetainedPluginConfiguration | None = None


class InstancePluginUnbound(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName


class InstancePluginConfigured(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    config: ValidatedPluginConfig
    credential_admissions: tuple[MessagingCredentialAdmission, ...] = ()


class InstancePluginSelected(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    slot: InstancePluginSelectionSlot
    name: PluginName


class InstancePluginActivated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    target: PluginActivationTarget


class InstancePluginActivationFailed(InstancePluginActivated):
    diagnostic: PluginActivationDiagnostic


INSTANCE_PLUGIN_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (INSTANCE_PLUGIN_ADMITTED, InstancePluginAdmitted),
    (INSTANCE_PLUGIN_REMOVED, InstancePluginRemoved),
    (INSTANCE_PLUGIN_BOUND, InstancePluginBound),
    (INSTANCE_PLUGIN_UNBOUND, InstancePluginUnbound),
    (INSTANCE_PLUGIN_CONFIGURED, InstancePluginConfigured),
    (INSTANCE_PLUGIN_SELECTED, InstancePluginSelected),
    (INSTANCE_PLUGIN_ACTIVATED, InstancePluginActivated),
    (INSTANCE_PLUGIN_ACTIVATION_FAILED, InstancePluginActivationFailed),
)


class InstancePluginTransitionError(ValueError):
    pass


def reduce_instance_plugin_message(
    state: BaseModel, message: Message
) -> InstancePluginState:
    current = require_closed_frozen_model_instance(
        state,
        model_type=InstancePluginState,
        location="plugin_messages.reduce_instance_plugin_message.state",
    )
    message_name = message.meta.name
    if message_name == INSTANCE_PLUGIN_ADMITTED:
        return _reduce_admitted(
            current, message, _payload(message, InstancePluginAdmitted)
        )
    if message_name == INSTANCE_PLUGIN_REMOVED:
        return _reduce_removed(current, _payload(message, InstancePluginRemoved))
    if message_name == INSTANCE_PLUGIN_BOUND:
        return _reduce_bound(current, message, _payload(message, InstancePluginBound))
    if message_name == INSTANCE_PLUGIN_UNBOUND:
        return _reduce_unbound(current, _payload(message, InstancePluginUnbound))
    if message_name == INSTANCE_PLUGIN_CONFIGURED:
        return _reduce_configured(
            current, message, _payload(message, InstancePluginConfigured)
        )
    if message_name == INSTANCE_PLUGIN_SELECTED:
        return _reduce_selected(
            current, message, _payload(message, InstancePluginSelected)
        )
    if message_name == INSTANCE_PLUGIN_ACTIVATED:
        return _reduce_activation(
            current,
            message,
            _payload(message, InstancePluginActivated),
            phase=PluginActivationPhase.ACTIVE,
        )
    if message_name == INSTANCE_PLUGIN_ACTIVATION_FAILED:
        return _reduce_activation(
            current,
            message,
            _payload(message, InstancePluginActivationFailed),
            phase=PluginActivationPhase.FAILED,
        )
    raise InstancePluginTransitionError(
        "plugin_messages.reduce_instance_plugin_message: unexpected Message; "
        f"message_id={message.meta.id!r} name={message_name!r}"
    )


def _reduce_admitted(
    state: InstancePluginState, message: Message, payload: InstancePluginAdmitted
) -> InstancePluginState:
    if state.refused_package(payload.name, payload.version) is not None:
        raise InstancePluginTransitionError(
            "instance.plugin_admitted identity is held by a refused package; "
            "remove it first; "
            f"name={payload.name!r} version={payload.version!r}"
        )
    existing = state.package(payload.name, payload.version)
    if existing is not None:
        if existing.content_digest == payload.content_digest:
            return state
        raise InstancePluginTransitionError(
            "instance.plugin_admitted immutable version conflict; "
            f"name={payload.name!r} version={payload.version!r} "
            f"existing_digest={existing.content_digest!r} "
            f"received_digest={payload.content_digest!r}"
        )
    if any(
        package.package_id == payload.package_id
        for package in (*state.packages, *state.refused_packages)
    ):
        raise InstancePluginTransitionError(
            "instance.plugin_admitted package ResourceId already exists; "
            f"package_id={payload.package_id!r}"
        )
    manifest = payload.accepted_manifest()
    if manifest is None:
        if not isinstance(payload.manifest, dict):
            raise InstancePluginTransitionError(
                "instance.plugin_admitted manifest is not a JSON object; "
                f"name={payload.name!r} version={payload.version!r}"
            )
        refused = RefusedPluginCatalogPackage(
            name=payload.name,
            version=payload.version,
            content_digest=payload.content_digest,
            package_id=payload.package_id,
            manifest=payload.manifest,
            admission_message_id=message.meta.id,
            admitted_for=payload.admitted_for,
        )
        return state.model_copy(
            update={"refused_packages": (*state.refused_packages, refused)}
        )
    package = PluginCatalogPackage(
        name=payload.name,
        version=payload.version,
        content_digest=payload.content_digest,
        package_id=payload.package_id,
        manifest=manifest,
        admission_message_id=message.meta.id,
        admitted_for=payload.admitted_for,
    )
    return state.model_copy(update={"packages": (*state.packages, package)})


def _reduce_removed(
    state: InstancePluginState, payload: InstancePluginRemoved
) -> InstancePluginState:
    refused = state.refused_package(payload.name, payload.version)
    if refused is not None:
        # Nothing can bind or depend on a package the running build rejects.
        return state.model_copy(
            update={
                "refused_packages": tuple(
                    item for item in state.refused_packages if item != refused
                )
            }
        )
    package = state.package(payload.name, payload.version)
    if package is None:
        raise InstancePluginTransitionError(
            "instance.plugin_removed package is absent; "
            f"name={payload.name!r} version={payload.version!r}"
        )
    blocking_binding = next(
        (
            binding
            for binding in state.bindings
            if binding.name == payload.name and binding.version == payload.version
        ),
        None,
    )
    dependents = tuple(
        candidate.name
        for candidate in state.packages
        if any(
            dependency.name == payload.name
            for dependency in candidate.manifest.plugin_dependencies
        )
    )
    if blocking_binding is not None or dependents:
        raise InstancePluginTransitionError(
            "instance.plugin_removed package is referenced; "
            f"name={payload.name!r} version={payload.version!r} "
            f"backend_binding={blocking_binding is not None!r} "
            f"dependents={dependents!r}"
        )
    return state.model_copy(
        update={"packages": tuple(item for item in state.packages if item != package)}
    )


def _reduce_bound(
    state: InstancePluginState, message: Message, payload: InstancePluginBound
) -> InstancePluginState:
    validate_plugin_namespace_segment(payload.name)
    package = state.package(payload.name, payload.version)
    if package is not None and package.content_digest != payload.content_digest:
        raise InstancePluginTransitionError(
            "instance.plugin_bound digest does not match Catalog package; "
            f"name={payload.name!r} version={payload.version!r}"
        )
    binding = PluginBinding(
        name=payload.name,
        version=payload.version,
        content_digest=payload.content_digest,
        binding_message_id=message.meta.id,
    )
    remaining_bindings = tuple(
        current for current in state.bindings if current.name != payload.name
    )
    configurations = tuple(
        current for current in state.configurations if current.name != payload.name
    )
    refused_configurations = tuple(
        current
        for current in state.refused_configurations
        if current.name != payload.name
    )
    saved = state.stored_configuration(payload.name)
    if saved is not None:
        retained = payload.configuration
        if retained is not None and retained.refusal is not None:
            refused_configurations = (
                *refused_configurations,
                RefusedInstancePluginConfiguration(
                    name=saved.name,
                    config=saved.config,
                    credential_admissions=saved.credential_admissions,
                    configuration_message_id=saved.configuration_message_id,
                    refusal=retained.refusal,
                ),
            )
        elif (
            retained is not None
            or saved.config.content_digest == payload.content_digest
        ):
            # The message that configured the Plugin stays its authority.
            configurations = (
                *configurations,
                InstancePluginConfiguration(
                    name=saved.name,
                    config=saved.config.model_copy(
                        update={"content_digest": payload.content_digest}
                    ),
                    credential_admissions=saved.credential_admissions,
                    configuration_message_id=saved.configuration_message_id,
                ),
            )
    return state.model_copy(
        update={
            "bindings": (*remaining_bindings, binding),
            "configurations": configurations,
            "refused_configurations": refused_configurations,
        }
    )


def _reduce_unbound(
    state: InstancePluginState, payload: InstancePluginUnbound
) -> InstancePluginState:
    if state.binding(payload.name) is None:
        raise InstancePluginTransitionError(
            f"instance.plugin_unbound Plugin is not bound; name={payload.name!r}"
        )
    if any(selection.name == payload.name for selection in state.selections):
        raise InstancePluginTransitionError(
            f"instance.plugin_unbound Plugin remains selected; name={payload.name!r}"
        )
    return state.model_copy(
        update={
            "bindings": tuple(
                binding for binding in state.bindings if binding.name != payload.name
            ),
            "configurations": tuple(
                config for config in state.configurations if config.name != payload.name
            ),
            "refused_configurations": tuple(
                config
                for config in state.refused_configurations
                if config.name != payload.name
            ),
        }
    )


def _reduce_configured(
    state: InstancePluginState, message: Message, payload: InstancePluginConfigured
) -> InstancePluginState:
    binding = state.binding(payload.name)
    if binding is None or payload.config.content_digest != binding.content_digest:
        raise InstancePluginTransitionError(
            "instance.plugin_configured config does not match exact binding; "
            f"name={payload.name!r}"
        )
    record = InstancePluginConfiguration(
        name=payload.name,
        config=payload.config,
        credential_admissions=payload.credential_admissions,
        configuration_message_id=message.meta.id,
    )
    remaining = tuple(
        config for config in state.configurations if config.name != payload.name
    )
    return state.model_copy(
        update={
            "configurations": (*remaining, record),
            "refused_configurations": tuple(
                config
                for config in state.refused_configurations
                if config.name != payload.name
            ),
        }
    )


def _reduce_selected(
    state: InstancePluginState, message: Message, payload: InstancePluginSelected
) -> InstancePluginState:
    if state.binding(payload.name) is None:
        raise InstancePluginTransitionError(
            f"instance.plugin_selected Plugin must be bound; name={payload.name!r}"
        )
    selection = InstancePluginSelection(
        slot=payload.slot,
        name=payload.name,
        selection_message_id=message.meta.id,
    )
    remaining = tuple(
        current for current in state.selections if current.slot is not payload.slot
    )
    return state.model_copy(update={"selections": (*remaining, selection)})


def _reduce_activation(
    state: InstancePluginState,
    message: Message,
    payload: InstancePluginActivated | InstancePluginActivationFailed,
    *,
    phase: PluginActivationPhase,
) -> InstancePluginState:
    diagnostic = (
        payload.diagnostic
        if isinstance(payload, InstancePluginActivationFailed)
        else None
    )
    record = InstancePluginActivation(
        name=payload.name,
        activation=PluginActivationRecord(
            target=payload.target,
            phase=phase,
            outcome_message_id=message.meta.id,
            diagnostic=diagnostic,
        ),
    )
    remaining = tuple(item for item in state.activations if item.name != payload.name)
    return state.model_copy(update={"activations": (*remaining, record)})


def _payload[PayloadT: BaseModel](message: Message, model: type[PayloadT]) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=model,
        location=(
            "plugin_messages.payload "
            f"message_id={message.meta.id!r} name={message.meta.name!r}"
        ),
    )


__all__ = [
    "INSTANCE_PLUGIN_ACTIVATED",
    "INSTANCE_PLUGIN_ACTIVATION_FAILED",
    "INSTANCE_PLUGIN_ADMITTED",
    "INSTANCE_PLUGIN_BOUND",
    "INSTANCE_PLUGIN_CONFIGURED",
    "INSTANCE_PLUGIN_PAYLOADS",
    "INSTANCE_PLUGIN_REMOVED",
    "INSTANCE_PLUGIN_SELECTED",
    "INSTANCE_PLUGIN_UNBOUND",
    "InstancePluginActivated",
    "InstancePluginActivationFailed",
    "InstancePluginAdmitted",
    "InstancePluginBound",
    "InstancePluginConfigured",
    "InstancePluginRemoved",
    "InstancePluginSelected",
    "InstancePluginTransitionError",
    "InstancePluginUnbound",
    "RetainedPluginConfiguration",
    "reduce_instance_plugin_message",
]
