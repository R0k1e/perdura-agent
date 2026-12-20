"""The declared durable contract of every Instance current-state partition."""

from __future__ import annotations

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    migrate_persisted_security,
)
from perdura.abi.plugin.email import EmailBinding, EmailConnection
from perdura.abi.plugin.gateway import GatewayProfile, GatewaySession
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextDirectoryRecord,
    ContextTombstone,
    directory_record_context_id,
)
from perdura.kernel.instance.dashboard_seen import DashboardSeenRecord
from perdura.kernel.instance.im_discovery_models import IMDiscoveryRecord
from perdura.kernel.instance.plugin_catalog import (
    PluginCatalogPackage,
    RefusedPluginCatalogPackage,
    StoredPluginCatalogPackage,
)
from perdura.kernel.instance.plugins import (
    InstancePluginActivation,
    InstancePluginConfiguration,
    InstancePluginSelection,
    RefusedInstancePluginConfiguration,
    StoredInstancePluginConfiguration,
)
from perdura.kernel.instance.settings_models import (
    InstanceModelRecord,
    InstanceRetrySettings,
    InstanceSecretBinding,
    InstanceSettingField,
    InstanceSettingsState,
    migrate_persisted_retention_key,
)
from perdura.kernel.instance.setup import InstanceSetupState
from perdura.kernel.instance.webhook_delivery_state import WebhookDeliveryRecord
from perdura.kernel.instance.webhooks import WebhookEndpointRecord
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    adapted_partition_contract,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import (
    INSTANCE_STATE_PARTITIONS,
    ActorStatePartition,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

_INSTANCE_DEFAULTS = InstanceSettingsState()


class InstanceSettingsScalarRecord(BaseModel):
    """The scalar half of Instance settings, stored as one singleton record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_model_id: str
    seed: int
    temperature: float
    context_budget_measured_factor: float
    context_budget_estimated_factor: float
    code_context_keep_steps: int
    observation_window: int
    # Additive (PROMPT-TAIL-004): decodes to 30, the default when this field was
    # added, for every record persisted before it existed. InstanceSettingsState
    # now defaults to 40 for new Instances.
    observation_window_ceiling: int = 30
    user_timezone: str | None
    interaction_popup_enabled: bool
    interaction_sound_enabled: bool
    trace_enabled: bool = _INSTANCE_DEFAULTS.trace_enabled
    retention_max_diagnostics: int = Field(
        default=_INSTANCE_DEFAULTS.retention_max_diagnostics, ge=1
    )
    evaluation_preset: bool = _INSTANCE_DEFAULTS.evaluation_preset
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True
    # A record persisted before this field existed admits the state default.
    subagents_enabled: bool = _INSTANCE_DEFAULTS.subagents_enabled
    always_allow: tuple[AlwaysAllowEntry, ...] = ()
    security_migration_notice: str | None = None
    retry: InstanceRetrySettings
    explicit_fields: tuple[InstanceSettingField, ...]

    @model_validator(mode="before")
    @classmethod
    def _migrate_removed_security_keys(cls, value: object) -> object:
        return migrate_persisted_security(migrate_persisted_retention_key(value))


class InstanceContextRootRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    personal_context_id: ContextId | None


INSTANCE_CONTEXT_ROOT = singleton_partition_contract(
    ActorStatePartition.INSTANCE_CONTEXT_ROOT,
    InstanceContextRootRecord,
)
INSTANCE_CONTEXT_PROVISIONING = adapted_partition_contract(
    ActorStatePartition.INSTANCE_CONTEXT_PROVISIONING,
    ContextDirectoryRecord,
    TypeAdapter[ContextDirectoryEntry | ContextTombstone](ContextDirectoryRecord),
    lambda record: actor_state_record_key(str(directory_record_context_id(record))),
)

INSTANCE_DASHBOARD_SEEN = keyed_partition_contract(
    ActorStatePartition.INSTANCE_DASHBOARD_SEEN,
    DashboardSeenRecord,
    lambda record: actor_state_record_key(
        record.kind.value, str(record.context_id), record.subject
    ),
)

INSTANCE_SETUP = singleton_partition_contract(
    ActorStatePartition.INSTANCE_SETUP,
    InstanceSetupState,
)
INSTANCE_SETTINGS = singleton_partition_contract(
    ActorStatePartition.INSTANCE_SETTINGS,
    InstanceSettingsScalarRecord,
)
INSTANCE_SETTINGS_MODEL = keyed_partition_contract(
    ActorStatePartition.INSTANCE_SETTINGS_MODEL,
    InstanceModelRecord,
    lambda model: actor_state_record_key(model.model_id),
)
INSTANCE_SETTINGS_SECRET_BINDING = keyed_partition_contract(
    ActorStatePartition.INSTANCE_SETTINGS_SECRET_BINDING,
    InstanceSecretBinding,
    lambda binding: actor_state_record_key(str(binding.name)),
)
# A stored manifest the running build rejects refuses only its package
# (PLUGIN-PACKAGE-REFUSAL-001), never the Instance store.
INSTANCE_PLUGIN_PACKAGE = adapted_partition_contract(
    ActorStatePartition.INSTANCE_PLUGIN_PACKAGE,
    StoredPluginCatalogPackage,
    TypeAdapter[PluginCatalogPackage | RefusedPluginCatalogPackage](
        StoredPluginCatalogPackage
    ),
    lambda package: actor_state_record_key(str(package.name), str(package.version)),
)
INSTANCE_PLUGIN_BINDING = keyed_partition_contract(
    ActorStatePartition.INSTANCE_PLUGIN_BINDING,
    PluginBinding,
    lambda binding: actor_state_record_key(str(binding.name)),
)
INSTANCE_PLUGIN_CONFIGURATION = adapted_partition_contract(
    ActorStatePartition.INSTANCE_PLUGIN_CONFIGURATION,
    StoredInstancePluginConfiguration,
    TypeAdapter[InstancePluginConfiguration | RefusedInstancePluginConfiguration](
        StoredInstancePluginConfiguration
    ),
    lambda configuration: actor_state_record_key(str(configuration.name)),
)
INSTANCE_PLUGIN_SELECTION = keyed_partition_contract(
    ActorStatePartition.INSTANCE_PLUGIN_SELECTION,
    InstancePluginSelection,
    lambda selection: actor_state_record_key(selection.slot.value),
)
INSTANCE_PLUGIN_ACTIVATION = keyed_partition_contract(
    ActorStatePartition.INSTANCE_PLUGIN_ACTIVATION,
    InstancePluginActivation,
    lambda activation: actor_state_record_key(str(activation.name)),
)
INSTANCE_IM_DISCOVERY = keyed_partition_contract(
    ActorStatePartition.INSTANCE_IM_DISCOVERY,
    IMDiscoveryRecord,
    lambda record: actor_state_record_key(str(record.header.source_key)),
)
INSTANCE_GATEWAY_PROFILE = keyed_partition_contract(
    ActorStatePartition.INSTANCE_GATEWAY_PROFILE,
    GatewayProfile,
    lambda profile: actor_state_record_key(str(profile.profile_id)),
)
INSTANCE_GATEWAY_SESSION = keyed_partition_contract(
    ActorStatePartition.INSTANCE_GATEWAY_SESSION,
    GatewaySession,
    lambda session: actor_state_record_key(str(session.session_id)),
)
INSTANCE_EMAIL_CONNECTION = keyed_partition_contract(
    ActorStatePartition.INSTANCE_EMAIL_CONNECTION,
    EmailConnection,
    lambda connection: actor_state_record_key(str(connection.connection_id)),
)
INSTANCE_EMAIL_BINDING = keyed_partition_contract(
    ActorStatePartition.INSTANCE_EMAIL_BINDING,
    EmailBinding,
    lambda binding: actor_state_record_key(str(binding.binding_id)),
)
INSTANCE_GATEWAY_RUNTIME_FAILURE = keyed_partition_contract(
    ActorStatePartition.INSTANCE_GATEWAY_RUNTIME_FAILURE,
    GatewayProfileRuntimeFailure,
    lambda failure: actor_state_record_key(str(failure.profile_id)),
)
INSTANCE_GATEWAY_RUNTIME_READY = keyed_partition_contract(
    ActorStatePartition.INSTANCE_GATEWAY_RUNTIME_READY,
    GatewayProfileRuntimeReady,
    lambda ready: actor_state_record_key(str(ready.profile_id)),
)
INSTANCE_WEBHOOK_ENDPOINT = keyed_partition_contract(
    ActorStatePartition.INSTANCE_WEBHOOK_ENDPOINT,
    WebhookEndpointRecord,
    lambda endpoint: actor_state_record_key(str(endpoint.config.endpoint_id)),
)
INSTANCE_WEBHOOK_DELIVERY = keyed_partition_contract(
    ActorStatePartition.INSTANCE_WEBHOOK_DELIVERY,
    WebhookDeliveryRecord,
    lambda delivery: actor_state_record_key(str(delivery.received_message_id)),
)
INSTANCE_RESOURCE = keyed_partition_contract(
    ActorStatePartition.INSTANCE_RESOURCE,
    ResourceRecord,
    lambda record: actor_state_record_key(str(record.resource_id)),
)


INSTANCE_PARTITION_CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    INSTANCE_CONTEXT_PROVISIONING,
    INSTANCE_CONTEXT_ROOT,
    INSTANCE_DASHBOARD_SEEN,
    INSTANCE_EMAIL_BINDING,
    INSTANCE_EMAIL_CONNECTION,
    INSTANCE_GATEWAY_PROFILE,
    INSTANCE_GATEWAY_RUNTIME_FAILURE,
    INSTANCE_GATEWAY_RUNTIME_READY,
    INSTANCE_GATEWAY_SESSION,
    INSTANCE_IM_DISCOVERY,
    INSTANCE_PLUGIN_ACTIVATION,
    INSTANCE_PLUGIN_BINDING,
    INSTANCE_PLUGIN_CONFIGURATION,
    INSTANCE_PLUGIN_PACKAGE,
    INSTANCE_PLUGIN_SELECTION,
    INSTANCE_RESOURCE,
    INSTANCE_SETTINGS,
    INSTANCE_SETTINGS_MODEL,
    INSTANCE_SETTINGS_SECRET_BINDING,
    INSTANCE_SETUP,
    INSTANCE_WEBHOOK_DELIVERY,
    INSTANCE_WEBHOOK_ENDPOINT,
)

_DECLARED = tuple(contract.partition for contract in INSTANCE_PARTITION_CONTRACTS)
if _DECLARED != INSTANCE_STATE_PARTITIONS:
    raise ValueError(
        "instance_state_contracts.py: every Instance partition needs exactly one "
        "declared contract, in canonical order; "
        f"declared={[partition.value for partition in _DECLARED]!r} "
        f"required={[partition.value for partition in INSTANCE_STATE_PARTITIONS]!r}"
    )


__all__ = [
    "INSTANCE_CONTEXT_PROVISIONING",
    "INSTANCE_CONTEXT_ROOT",
    "INSTANCE_DASHBOARD_SEEN",
    "INSTANCE_EMAIL_BINDING",
    "INSTANCE_EMAIL_CONNECTION",
    "INSTANCE_GATEWAY_PROFILE",
    "INSTANCE_GATEWAY_RUNTIME_FAILURE",
    "INSTANCE_GATEWAY_RUNTIME_READY",
    "INSTANCE_GATEWAY_SESSION",
    "INSTANCE_IM_DISCOVERY",
    "INSTANCE_PARTITION_CONTRACTS",
    "INSTANCE_PLUGIN_ACTIVATION",
    "INSTANCE_PLUGIN_BINDING",
    "INSTANCE_PLUGIN_CONFIGURATION",
    "INSTANCE_PLUGIN_PACKAGE",
    "INSTANCE_PLUGIN_SELECTION",
    "INSTANCE_RESOURCE",
    "INSTANCE_SETTINGS",
    "INSTANCE_SETTINGS_MODEL",
    "INSTANCE_SETTINGS_SECRET_BINDING",
    "INSTANCE_SETUP",
    "INSTANCE_WEBHOOK_DELIVERY",
    "INSTANCE_WEBHOOK_ENDPOINT",
    "InstanceContextRootRecord",
    "InstanceSettingsScalarRecord",
]
