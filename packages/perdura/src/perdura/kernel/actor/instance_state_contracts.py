"""The declared durable contract of every Instance current-state partition.

An Instance keeps one partition per object: its directory of Contexts, its
settings, its plugins, its connections (IM, email and webhooks) and its
resources. A partition that holds several kinds of record tells them apart by
the kind each record key starts with.
"""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from typing import Protocol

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
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateRecordKey,
    ActorStateStoredRecord,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionContract,
    ActorStatePartitionDeclaration,
    ActorStateUpgradeFailed,
    adapted_partition_contract,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import (
    INSTANCE_STATE_PARTITIONS,
    ActorStatePartition,
)
from perdura.kernel.messaging.actor_state_planning import PartitionSegment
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


class InstanceStateKind[PayloadT: BaseModel]:
    """One kind of record in an Instance partition that holds several.

    Every record key of the kind starts with the kind's name, so the kinds of
    one partition never share a key; the payload keeps the shape the kind's
    records have always had.
    """

    def __init__(
        self, kind: str, contract: ActorStatePartitionContract[PayloadT]
    ) -> None:
        self.kind = kind
        self.contract = contract

    @property
    def partition(self) -> ActorStatePartition:
        return self.contract.partition

    @property
    def payload_adapter(self) -> TypeAdapter[PayloadT]:
        return self.contract.payload_adapter

    @property
    def payload_annotation(self) -> object:
        return self.contract.payload_annotation

    def current_structure_digest(self) -> str:
        return self.contract.current_structure_digest()

    def owns_key(self, key: ActorStateRecordKey | str) -> bool:
        return str(key).startswith(f"{self.kind}\0")

    def records(
        self, materialization: ActorCurrentStateMaterialization
    ) -> tuple[ActorStateStoredRecord, ...]:
        return tuple(
            record
            for record in materialization.records_for_partition(self.partition)
            if self.owns_key(record.record_key)
        )

    def decode_record(self, record: ActorStateStoredRecord) -> PayloadT:
        return self.contract.decode_record(record)

    def payloads(
        self, materialization: ActorCurrentStateMaterialization
    ) -> tuple[PayloadT, ...]:
        return tuple(
            self.contract.decode_record(record)
            for record in self.records(materialization)
        )

    def singleton(self, materialization: ActorCurrentStateMaterialization) -> PayloadT:
        payloads = self.payloads(materialization)
        if len(payloads) != 1:
            raise ValueError(
                "InstanceStateKind.singleton: expected exactly one record; "
                f"partition={self.partition.value!r} kind={self.kind!r} "
                f"count={len(payloads)}"
            )
        return payloads[0]

    def segment(self, payloads: tuple[PayloadT, ...]) -> PartitionSegment:
        return self.contract.segment(payloads)

    def singleton_segment[SourceT](
        self, source: SourceT, payload_of: Callable[[SourceT], PayloadT]
    ) -> PartitionSegment:
        key = actor_state_record_key(self.kind, _SINGLETON)
        return self.contract.derived_segment(
            (), (source,), payload_of, key_of=lambda _source: key
        )


class InstanceKindDeclaration(Protocol):
    """The payload-agnostic view of one kind of an Instance partition."""

    @property
    def kind(self) -> str: ...

    @property
    def partition(self) -> ActorStatePartition: ...

    @property
    def payload_annotation(self) -> object: ...

    def current_structure_digest(self) -> str: ...

    def owns_key(self, key: ActorStateRecordKey | str) -> bool: ...

    def decode_record(self, record: ActorStateStoredRecord) -> BaseModel: ...


class InstanceObjectPartition:
    """The one partition of an Instance object and the kinds it holds, in order."""

    def __init__(
        self,
        partition: ActorStatePartition,
        kinds: tuple[InstanceKindDeclaration, ...],
    ) -> None:
        names = tuple(kind.kind for kind in kinds)
        if (
            not kinds
            or len(set(names)) != len(names)
            or any(kind.partition is not partition for kind in kinds)
        ):
            raise ValueError(
                "InstanceObjectPartition: every kind is named once and belongs "
                f"to the partition; partition={partition.value!r} kinds={names!r}"
            )
        self.partition = partition
        self.kinds = kinds

    @property
    def payload_annotation(self) -> object:
        return tuple((kind.kind, kind.payload_annotation) for kind in self.kinds)

    def current_structure_digest(self) -> str:
        material = "\n".join(
            f"{kind.kind}={kind.current_structure_digest()}" for kind in self.kinds
        )
        return sha256(material.encode("utf-8")).hexdigest()

    def kind_of(self, key: ActorStateRecordKey | str) -> InstanceKindDeclaration:
        for kind in self.kinds:
            if kind.owns_key(key):
                return kind
        raise ActorStateUpgradeFailed(
            "InstanceObjectPartition: record key names no kind of its partition; "
            f"partition={self.partition.value!r} record_key={key!r}"
        )

    def decode_record(self, record: ActorStateStoredRecord) -> BaseModel:
        return self.kind_of(record.record_key).decode_record(record)


_SINGLETON = "singleton"


def _kind[ModelT: BaseModel](
    partition: ActorStatePartition,
    kind: str,
    payload_model: type[ModelT],
    identity: Callable[[ModelT], tuple[str, ...]],
) -> InstanceStateKind[ModelT]:
    return InstanceStateKind(
        kind,
        keyed_partition_contract(
            partition,
            payload_model,
            lambda payload: actor_state_record_key(kind, *identity(payload)),
        ),
    )


def _adapted_kind[PayloadT: BaseModel](
    partition: ActorStatePartition,
    kind: str,
    payload_annotation: object,
    payload_adapter: TypeAdapter[PayloadT],
    identity: Callable[[PayloadT], tuple[str, ...]],
) -> InstanceStateKind[PayloadT]:
    return InstanceStateKind(
        kind,
        adapted_partition_contract(
            partition,
            payload_annotation,
            payload_adapter,
            lambda payload: actor_state_record_key(kind, *identity(payload)),
        ),
    )


def _singleton_kind[ModelT: BaseModel](
    partition: ActorStatePartition, kind: str, payload_model: type[ModelT]
) -> InstanceStateKind[ModelT]:
    return _kind(partition, kind, payload_model, lambda _payload: (_SINGLETON,))


_DIRECTORY = ActorStatePartition.INSTANCE_DIRECTORY
_SETTINGS = ActorStatePartition.INSTANCE_SETTINGS
_PLUGIN = ActorStatePartition.INSTANCE_PLUGIN
_CONNECTION = ActorStatePartition.INSTANCE_CONNECTION

INSTANCE_CONTEXT_PROVISIONING = _adapted_kind(
    _DIRECTORY,
    "context",
    ContextDirectoryRecord,
    TypeAdapter[ContextDirectoryEntry | ContextTombstone](ContextDirectoryRecord),
    lambda record: (str(directory_record_context_id(record)),),
)
INSTANCE_CONTEXT_ROOT = _singleton_kind(_DIRECTORY, "root", InstanceContextRootRecord)

INSTANCE_SETUP = _singleton_kind(_SETTINGS, "setup", InstanceSetupState)
INSTANCE_SETTINGS = _singleton_kind(_SETTINGS, "settings", InstanceSettingsScalarRecord)
INSTANCE_SETTINGS_MODEL = _kind(
    _SETTINGS, "model", InstanceModelRecord, lambda model: (model.model_id,)
)
INSTANCE_SETTINGS_SECRET_BINDING = _kind(
    _SETTINGS,
    "secret_binding",
    InstanceSecretBinding,
    lambda binding: (str(binding.name),),
)
INSTANCE_DASHBOARD_SEEN = _kind(
    _SETTINGS,
    "dashboard_seen",
    DashboardSeenRecord,
    lambda record: (record.kind.value, str(record.context_id), record.subject),
)

# A stored manifest the running build rejects refuses only its package
# (PLUGIN-PACKAGE-REFUSAL-001), never the Instance store.
INSTANCE_PLUGIN_PACKAGE = _adapted_kind(
    _PLUGIN,
    "package",
    StoredPluginCatalogPackage,
    TypeAdapter[PluginCatalogPackage | RefusedPluginCatalogPackage](
        StoredPluginCatalogPackage
    ),
    lambda package: (str(package.name), str(package.version)),
)
INSTANCE_PLUGIN_BINDING = _kind(
    _PLUGIN, "binding", PluginBinding, lambda binding: (str(binding.name),)
)
INSTANCE_PLUGIN_CONFIGURATION = _adapted_kind(
    _PLUGIN,
    "configuration",
    StoredInstancePluginConfiguration,
    TypeAdapter[InstancePluginConfiguration | RefusedInstancePluginConfiguration](
        StoredInstancePluginConfiguration
    ),
    lambda configuration: (str(configuration.name),),
)
INSTANCE_PLUGIN_SELECTION = _kind(
    _PLUGIN,
    "selection",
    InstancePluginSelection,
    lambda selection: (selection.slot.value,),
)
INSTANCE_PLUGIN_ACTIVATION = _kind(
    _PLUGIN,
    "activation",
    InstancePluginActivation,
    lambda activation: (str(activation.name),),
)

INSTANCE_IM_DISCOVERY = _kind(
    _CONNECTION,
    "im_discovery",
    IMDiscoveryRecord,
    lambda record: (str(record.header.source_key),),
)
INSTANCE_GATEWAY_PROFILE = _kind(
    _CONNECTION,
    "gateway_profile",
    GatewayProfile,
    lambda profile: (str(profile.profile_id),),
)
INSTANCE_GATEWAY_SESSION = _kind(
    _CONNECTION,
    "gateway_session",
    GatewaySession,
    lambda session: (str(session.session_id),),
)
INSTANCE_GATEWAY_RUNTIME_FAILURE = _kind(
    _CONNECTION,
    "gateway_runtime_failure",
    GatewayProfileRuntimeFailure,
    lambda failure: (str(failure.profile_id),),
)
INSTANCE_GATEWAY_RUNTIME_READY = _kind(
    _CONNECTION,
    "gateway_runtime_ready",
    GatewayProfileRuntimeReady,
    lambda ready: (str(ready.profile_id),),
)
INSTANCE_EMAIL_CONNECTION = _kind(
    _CONNECTION,
    "email_connection",
    EmailConnection,
    lambda connection: (str(connection.connection_id),),
)
INSTANCE_EMAIL_BINDING = _kind(
    _CONNECTION,
    "email_binding",
    EmailBinding,
    lambda binding: (str(binding.binding_id),),
)
INSTANCE_WEBHOOK_ENDPOINT = _kind(
    _CONNECTION,
    "webhook_endpoint",
    WebhookEndpointRecord,
    lambda endpoint: (str(endpoint.config.endpoint_id),),
)
INSTANCE_WEBHOOK_DELIVERY = _kind(
    _CONNECTION,
    "webhook_delivery",
    WebhookDeliveryRecord,
    lambda delivery: (str(delivery.received_message_id),),
)

# The one Instance object whose partition holds a single kind keeps its
# unprefixed record keys.
INSTANCE_RESOURCE = keyed_partition_contract(
    ActorStatePartition.INSTANCE_RESOURCE,
    ResourceRecord,
    lambda record: actor_state_record_key(str(record.resource_id)),
)

# Each partition's kinds, in the order the current-state projection reads them;
# that order is also the order of their records' ordinals.
INSTANCE_DIRECTORY = InstanceObjectPartition(
    _DIRECTORY, (INSTANCE_CONTEXT_PROVISIONING, INSTANCE_CONTEXT_ROOT)
)
INSTANCE_SETTINGS_PARTITION = InstanceObjectPartition(
    _SETTINGS,
    (
        INSTANCE_SETUP,
        INSTANCE_SETTINGS,
        INSTANCE_SETTINGS_MODEL,
        INSTANCE_SETTINGS_SECRET_BINDING,
        INSTANCE_DASHBOARD_SEEN,
    ),
)
INSTANCE_PLUGIN = InstanceObjectPartition(
    _PLUGIN,
    (
        INSTANCE_PLUGIN_PACKAGE,
        INSTANCE_PLUGIN_BINDING,
        INSTANCE_PLUGIN_CONFIGURATION,
        INSTANCE_PLUGIN_SELECTION,
        INSTANCE_PLUGIN_ACTIVATION,
    ),
)
INSTANCE_CONNECTION = InstanceObjectPartition(
    _CONNECTION,
    (
        INSTANCE_IM_DISCOVERY,
        INSTANCE_GATEWAY_PROFILE,
        INSTANCE_GATEWAY_SESSION,
        INSTANCE_GATEWAY_RUNTIME_FAILURE,
        INSTANCE_GATEWAY_RUNTIME_READY,
        INSTANCE_EMAIL_CONNECTION,
        INSTANCE_EMAIL_BINDING,
        INSTANCE_WEBHOOK_ENDPOINT,
        INSTANCE_WEBHOOK_DELIVERY,
    ),
)

INSTANCE_OBJECT_PARTITIONS: tuple[InstanceObjectPartition, ...] = (
    INSTANCE_CONNECTION,
    INSTANCE_DIRECTORY,
    INSTANCE_PLUGIN,
    INSTANCE_SETTINGS_PARTITION,
)

INSTANCE_PARTITION_CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = tuple(
    sorted(
        (*INSTANCE_OBJECT_PARTITIONS, INSTANCE_RESOURCE),
        key=lambda declaration: declaration.partition.value,
    )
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
    "INSTANCE_CONNECTION",
    "INSTANCE_CONTEXT_PROVISIONING",
    "INSTANCE_CONTEXT_ROOT",
    "INSTANCE_DASHBOARD_SEEN",
    "INSTANCE_DIRECTORY",
    "INSTANCE_EMAIL_BINDING",
    "INSTANCE_EMAIL_CONNECTION",
    "INSTANCE_GATEWAY_PROFILE",
    "INSTANCE_GATEWAY_RUNTIME_FAILURE",
    "INSTANCE_GATEWAY_RUNTIME_READY",
    "INSTANCE_GATEWAY_SESSION",
    "INSTANCE_IM_DISCOVERY",
    "INSTANCE_OBJECT_PARTITIONS",
    "INSTANCE_PARTITION_CONTRACTS",
    "INSTANCE_PLUGIN",
    "INSTANCE_PLUGIN_ACTIVATION",
    "INSTANCE_PLUGIN_BINDING",
    "INSTANCE_PLUGIN_CONFIGURATION",
    "INSTANCE_PLUGIN_PACKAGE",
    "INSTANCE_PLUGIN_SELECTION",
    "INSTANCE_RESOURCE",
    "INSTANCE_SETTINGS",
    "INSTANCE_SETTINGS_MODEL",
    "INSTANCE_SETTINGS_PARTITION",
    "INSTANCE_SETTINGS_SECRET_BINDING",
    "INSTANCE_SETUP",
    "INSTANCE_WEBHOOK_DELIVERY",
    "INSTANCE_WEBHOOK_ENDPOINT",
    "InstanceContextRootRecord",
    "InstanceKindDeclaration",
    "InstanceObjectPartition",
    "InstanceSettingsScalarRecord",
    "InstanceStateKind",
]
