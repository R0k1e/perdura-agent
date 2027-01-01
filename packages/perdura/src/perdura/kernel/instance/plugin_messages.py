"""Canonical Messages for the Instance Plugin Catalog and bindings."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.notice.message import (
    INTERNAL_REVALIDATION_CONTEXT,
    ExternalProtocolData,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.activation_diagnostics import PluginActivationDiagnostic
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmission
from perdura.abi.plugin.manifest import PluginManifest
from perdura.kernel.instance.plugins import (
    InstancePluginSelectionSlot,
)
from perdura.kernel.messaging.definition_publication_names import INSTANCE_PLUGIN_BOUND
from perdura.kernel.plugin_activation import (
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


__all__ = [
    "INSTANCE_PLUGIN_ACTIVATED",
    "INSTANCE_PLUGIN_ACTIVATION_FAILED",
    "INSTANCE_PLUGIN_ADMITTED",
    "INSTANCE_PLUGIN_BOUND",
    "INSTANCE_PLUGIN_CONFIGURED",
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
    "InstancePluginUnbound",
    "RetainedPluginConfiguration",
]
