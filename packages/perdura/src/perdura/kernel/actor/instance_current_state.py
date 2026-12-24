"""Instance current state as rows: what each partition holds, and how to write it.

The rows are the durable truth. `instance_partition_rows` reads the records an
Instance partition holds for one state, in ordinal order; `partition_row_delta`
turns a partition's stored rows into the writes that give it its resulting
rows; `assemble_instance_state` reads a state back from the rows on open.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextTombstone,
)
from perdura.kernel.instance.dashboard_seen import InstanceDashboardSeenState
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.plugin_catalog import (
    PluginCatalogPackage,
    RefusedPluginCatalogPackage,
)
from perdura.kernel.instance.plugins import (
    InstancePluginConfiguration,
    InstancePluginState,
    RefusedInstancePluginConfiguration,
)
from perdura.kernel.instance.settings_models import (
    HostEnvironmentDefaults,
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.kernel.instance.webhooks import (
    InstanceWebhookState,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStatePartitionDelta,
    ActorStateRecordKey,
    ActorStateRecordMove,
    ActorStateRecordValue,
    record_ordinals,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStatePartitionContract
from perdura.kernel.messaging.actor_state_partitions import (
    INSTANCE_STATE_PARTITIONS,
    ActorStatePartition,
)
from perdura.kernel.resource.models import ResourceScope, ResourceState
from pydantic import BaseModel

from .instance_state_contracts import (
    INSTANCE_CONNECTION,
    INSTANCE_CONTEXT_PROVISIONING,
    INSTANCE_CONTEXT_ROOT,
    INSTANCE_DASHBOARD_SEEN,
    INSTANCE_DIRECTORY,
    INSTANCE_EMAIL_BINDING,
    INSTANCE_EMAIL_CONNECTION,
    INSTANCE_GATEWAY_PROFILE,
    INSTANCE_GATEWAY_RUNTIME_FAILURE,
    INSTANCE_GATEWAY_RUNTIME_READY,
    INSTANCE_GATEWAY_SESSION,
    INSTANCE_IM_DISCOVERY,
    INSTANCE_PLUGIN,
    INSTANCE_PLUGIN_ACTIVATION,
    INSTANCE_PLUGIN_BINDING,
    INSTANCE_PLUGIN_CONFIGURATION,
    INSTANCE_PLUGIN_PACKAGE,
    INSTANCE_PLUGIN_SELECTION,
    INSTANCE_RESOURCE,
    INSTANCE_SETTINGS,
    INSTANCE_SETTINGS_MODEL,
    INSTANCE_SETTINGS_PARTITION,
    INSTANCE_SETTINGS_SECRET_BINDING,
    INSTANCE_SETUP,
    INSTANCE_WEBHOOK_DELIVERY,
    INSTANCE_WEBHOOK_ENDPOINT,
    InstanceContextRootRecord,
    InstanceSettingsScalarRecord,
    InstanceStateKind,
)
from .state import LOCAL_INSTANCE_ID, InstanceState

type InstanceRow = tuple[ActorStateRecordKey, BaseModel]
type InstanceRows = tuple[InstanceRow, ...]

# The Instance object each top-level state field belongs to: a Command that
# changes a field writes only that object's partition.
INSTANCE_FIELD_PARTITIONS: dict[str, ActorStatePartition] = {
    "setup": INSTANCE_SETTINGS_PARTITION.partition,
    "settings": INSTANCE_SETTINGS_PARTITION.partition,
    "dashboard_seen": INSTANCE_SETTINGS_PARTITION.partition,
    "contexts": INSTANCE_DIRECTORY.partition,
    "plugins": INSTANCE_PLUGIN.partition,
    "gateways": INSTANCE_CONNECTION.partition,
    "webhooks": INSTANCE_CONNECTION.partition,
    "resources": INSTANCE_RESOURCE.partition,
}


def _rows[PayloadT: BaseModel](
    kind: InstanceStateKind[PayloadT] | ActorStatePartitionContract[PayloadT],
    payloads: tuple[PayloadT, ...],
) -> InstanceRows:
    contract = kind.contract if isinstance(kind, InstanceStateKind) else kind
    key_of = contract.key_projector
    if key_of is None:
        raise ValueError("An Instance record derives its key from its payload")
    return tuple((key_of(payload), payload) for payload in payloads)


def _connection_rows(state: InstanceState) -> InstanceRows:
    gateways, webhooks = state.gateways, state.webhooks
    return (
        *_rows(INSTANCE_IM_DISCOVERY, gateways.im_discoveries),
        *_rows(INSTANCE_GATEWAY_PROFILE, gateways.profiles),
        *_rows(INSTANCE_GATEWAY_SESSION, gateways.sessions),
        *_rows(INSTANCE_GATEWAY_RUNTIME_FAILURE, gateways.runtime_failures),
        *_rows(INSTANCE_GATEWAY_RUNTIME_READY, gateways.runtime_ready),
        *_rows(INSTANCE_EMAIL_CONNECTION, gateways.email_connections),
        *_rows(INSTANCE_EMAIL_BINDING, gateways.email_bindings),
        *_rows(INSTANCE_WEBHOOK_ENDPOINT, webhooks.endpoints),
        *_rows(INSTANCE_WEBHOOK_DELIVERY, webhooks.deliveries),
    )


def _directory_rows(state: InstanceState) -> InstanceRows:
    contexts = state.contexts
    root = InstanceContextRootRecord(personal_context_id=contexts.personal_context_id)
    return (
        *_rows(INSTANCE_CONTEXT_PROVISIONING, (*contexts.entries, *contexts.deleted)),
        *_rows(INSTANCE_CONTEXT_ROOT, (root,)),
    )


def _plugin_rows(state: InstanceState) -> InstanceRows:
    plugins = state.plugins
    return (
        *_rows(INSTANCE_PLUGIN_PACKAGE, (*plugins.packages, *plugins.refused_packages)),
        *_rows(INSTANCE_PLUGIN_BINDING, plugins.bindings),
        *_rows(
            INSTANCE_PLUGIN_CONFIGURATION,
            (*plugins.configurations, *plugins.refused_configurations),
        ),
        *_rows(INSTANCE_PLUGIN_SELECTION, plugins.selections),
        *_rows(INSTANCE_PLUGIN_ACTIVATION, plugins.activations),
    )


def _resource_rows(state: InstanceState) -> InstanceRows:
    return _rows(INSTANCE_RESOURCE, state.resources.records)


def _settings_rows(state: InstanceState) -> InstanceRows:
    return (
        *_rows(INSTANCE_SETUP, (state.setup,)),
        *_rows(INSTANCE_SETTINGS, (_settings_scalar_record(state.settings),)),
        *_rows(INSTANCE_SETTINGS_MODEL, state.settings.models),
        *_rows(INSTANCE_SETTINGS_SECRET_BINDING, state.settings.secret_bindings),
        *_rows(INSTANCE_DASHBOARD_SEEN, state.dashboard_seen.records),
    )


# Each partition's records in ordinal order: its kinds in their declared order,
# and each kind's records in the order its state tuple holds them.
_PARTITION_ROWS: dict[ActorStatePartition, Callable[[InstanceState], InstanceRows]] = {
    INSTANCE_CONNECTION.partition: _connection_rows,
    INSTANCE_DIRECTORY.partition: _directory_rows,
    INSTANCE_PLUGIN.partition: _plugin_rows,
    INSTANCE_RESOURCE.partition: _resource_rows,
    INSTANCE_SETTINGS_PARTITION.partition: _settings_rows,
}
if tuple(sorted(_PARTITION_ROWS, key=lambda item: item.value)) != (
    INSTANCE_STATE_PARTITIONS
):
    raise ValueError(
        "instance_current_state.py: every Instance partition needs exactly one "
        "row projection"
    )


def instance_partition_rows(
    state: InstanceState, partition: ActorStatePartition
) -> InstanceRows:
    """The records one Instance partition holds for this state, in ordinal order."""

    return _PARTITION_ROWS[partition](state)


def partition_row_delta(
    partition: ActorStatePartition,
    stored: InstanceRows,
    resulting: InstanceRows,
) -> ActorStatePartitionDelta | None:
    """The writes that turn one partition's stored rows into its resulting rows.

    A record is written when it is new or its payload changed, moved when only
    its ordinal changed, and deleted when the partition no longer holds it.
    """

    stored_at = {
        key: (ordinal, payload)
        for ordinal, (key, payload) in zip(
            record_ordinals(partition, (key for key, _ in stored)), stored, strict=True
        )
    }
    upserts: list[ActorStateRecordValue] = []
    moves: list[ActorStateRecordMove] = []
    seen: set[ActorStateRecordKey] = set()
    for ordinal, (key, payload) in zip(
        record_ordinals(partition, (key for key, _ in resulting)),
        resulting,
        strict=True,
    ):
        if key in seen:
            raise ValueError(
                "An Instance partition holds one record per key; "
                f"partition={partition.value!r} record_key={key!r}"
            )
        seen.add(key)
        previous = stored_at.get(key)
        if previous is not None and (previous[1] is payload or previous[1] == payload):
            if previous[0] != ordinal:
                moves.append(ActorStateRecordMove(record_key=key, ordinal=ordinal))
            continue
        upserts.append(
            ActorStateRecordValue.capture(
                partition=partition, record_key=key, ordinal=ordinal, payload=payload
            )
        )
    deletes = tuple(sorted(stored_at.keys() - seen, key=str))
    if not upserts and not moves and not deletes:
        return None
    return ActorStatePartitionDelta(
        partition=partition,
        record_count=len(resulting),
        upserts=tuple(upserts),
        deletes=deletes,
        moves=tuple(moves),
    )


def plan_initial_instance_state(
    owner_id: ActorStateOwnerId,
) -> ActorStateInitialPlan:
    if owner_id != ActorStateOwnerId(str(LOCAL_INSTANCE_ID)):
        raise ValueError(
            "instance_current_state.py:plan_initial_instance_state: owner must "
            "be the local Instance identity; "
            f"owner_id={owner_id!r} expected_owner={str(LOCAL_INSTANCE_ID)!r}"
        )
    initial_state = InstanceState(settings=InstanceSettingsState())
    deltas: list[ActorStatePartitionDelta] = []
    for partition in INSTANCE_STATE_PARTITIONS:
        rows = instance_partition_rows(initial_state, partition)
        deltas.append(
            partition_row_delta(partition, (), rows)
            or ActorStatePartitionDelta(partition=partition, record_count=0)
        )
    return ActorStateInitialPlan(
        scope=MessageScope.INSTANCE,
        owner_id=owner_id,
        required_partitions=INSTANCE_STATE_PARTITIONS,
        partition_deltas=tuple(deltas),
    )


def assemble_instance_state(
    materialization: ActorCurrentStateMaterialization,
    *,
    host_defaults: HostEnvironmentDefaults,
) -> InstanceState:
    """Materialize instance state, with the host supplying its zone if none is set.

    `host_defaults` are resolved once by the composition root. They fill the one
    field the host is the authority for, the timezone, and only where nothing
    was stored: a value the operator set explicitly is theirs and survives
    untouched. Nothing the host supplied here is written back, so a host that
    later reports a different zone is followed. The Agent language is never the
    host's: an instance that set none has none.
    """
    root = materialization.root
    if root is None:
        return InstanceState(
            settings=InstanceSettingsState(user_timezone=host_defaults.timezone_name)
        )
    if root.scope is not MessageScope.INSTANCE or root.owner_id != str(
        LOCAL_INSTANCE_ID
    ):
        raise ValueError(
            "assemble_instance_state: root identity does not describe the local "
            "Instance Actor; "
            f"scope={root.scope.value!r} owner_id={root.owner_id!r}"
        )
    setup = INSTANCE_SETUP.singleton(materialization)
    scalar = INSTANCE_SETTINGS.singleton(materialization)
    stored = scalar.model_dump(mode="python", round_trip=True)
    settings = InstanceSettingsState(
        **{
            **stored,
            # An instance that never set a zone runs in the host's, not in a UTC
            # nobody chose. A stored value is the operator's own and is kept.
            "user_timezone": stored.get("user_timezone") or host_defaults.timezone_name,
        },
        models=INSTANCE_SETTINGS_MODEL.payloads(materialization),
        secret_bindings=INSTANCE_SETTINGS_SECRET_BINDING.payloads(materialization),
    )
    return InstanceState(
        log_position=root.position,
        setup=setup,
        settings=settings,
        contexts=_context_directory(materialization),
        dashboard_seen=InstanceDashboardSeenState(
            records=INSTANCE_DASHBOARD_SEEN.payloads(materialization)
        ),
        plugins=InstancePluginState(
            packages=tuple(
                package
                for package in INSTANCE_PLUGIN_PACKAGE.payloads(materialization)
                if isinstance(package, PluginCatalogPackage)
            ),
            refused_packages=tuple(
                package
                for package in INSTANCE_PLUGIN_PACKAGE.payloads(materialization)
                if isinstance(package, RefusedPluginCatalogPackage)
            ),
            bindings=INSTANCE_PLUGIN_BINDING.payloads(materialization),
            configurations=tuple(
                configuration
                for configuration in INSTANCE_PLUGIN_CONFIGURATION.payloads(
                    materialization
                )
                if isinstance(configuration, InstancePluginConfiguration)
            ),
            refused_configurations=tuple(
                configuration
                for configuration in INSTANCE_PLUGIN_CONFIGURATION.payloads(
                    materialization
                )
                if isinstance(configuration, RefusedInstancePluginConfiguration)
            ),
            selections=INSTANCE_PLUGIN_SELECTION.payloads(materialization),
            activations=INSTANCE_PLUGIN_ACTIVATION.payloads(materialization),
        ),
        gateways=InstanceGatewayState(
            profiles=INSTANCE_GATEWAY_PROFILE.payloads(materialization),
            im_discoveries=INSTANCE_IM_DISCOVERY.payloads(materialization),
            sessions=INSTANCE_GATEWAY_SESSION.payloads(materialization),
            email_connections=INSTANCE_EMAIL_CONNECTION.payloads(materialization),
            email_bindings=INSTANCE_EMAIL_BINDING.payloads(materialization),
            runtime_failures=INSTANCE_GATEWAY_RUNTIME_FAILURE.payloads(materialization),
            runtime_ready=INSTANCE_GATEWAY_RUNTIME_READY.payloads(materialization),
        ),
        webhooks=InstanceWebhookState(
            endpoints=INSTANCE_WEBHOOK_ENDPOINT.payloads(materialization),
            deliveries=INSTANCE_WEBHOOK_DELIVERY.payloads(materialization),
        ),
        resources=ResourceState(
            scope=ResourceScope.INSTANCE,
            records=INSTANCE_RESOURCE.payloads(materialization),
        ),
    )


def _context_directory(
    materialization: ActorCurrentStateMaterialization,
) -> ContextDirectory:
    records = INSTANCE_CONTEXT_PROVISIONING.payloads(materialization)
    return ContextDirectory(
        personal_context_id=INSTANCE_CONTEXT_ROOT.singleton(
            materialization
        ).personal_context_id,
        entries=tuple(
            record for record in records if isinstance(record, ContextDirectoryEntry)
        ),
        deleted=tuple(
            record for record in records if isinstance(record, ContextTombstone)
        ),
    )


def _settings_scalar_record(
    settings: InstanceSettingsState,
) -> InstanceSettingsScalarRecord:
    """Project the settings a scope actually set, and nothing the host filled.

    The host fills both profile fields during materialization, so the state
    this record is built from carries a value whether or not a scope chose
    one. Persisting that value would record a choice nobody made, and the
    instance would then be pinned to the host it first ran on: a later host
    with a different zone or language would lose to the stored copy, while
    `explicit_fields` -- the authority on what was set -- still said nothing
    was. Only what a scope set is stored.
    """

    explicit = frozenset(settings.explicit_fields)
    return InstanceSettingsScalarRecord(
        default_model_id=settings.default_model_id,
        seed=settings.seed,
        temperature=settings.temperature,
        context_budget_measured_factor=settings.context_budget_measured_factor,
        context_budget_estimated_factor=settings.context_budget_estimated_factor,
        code_context_keep_steps=settings.code_context_keep_steps,
        observation_window=settings.observation_window,
        observation_window_ceiling=settings.observation_window_ceiling,
        user_timezone=(
            settings.user_timezone
            if InstanceSettingField.USER_TIMEZONE in explicit
            else None
        ),
        interaction_popup_enabled=settings.interaction_popup_enabled,
        interaction_sound_enabled=settings.interaction_sound_enabled,
        trace_enabled=settings.trace_enabled,
        retention_max_diagnostics=settings.retention_max_diagnostics,
        evaluation_preset=settings.evaluation_preset,
        sandbox=settings.sandbox,
        approval=settings.approval,
        network=settings.network,
        subagents_enabled=settings.subagents_enabled,
        always_allow=settings.always_allow,
        security_migration_notice=settings.security_migration_notice,
        retry=settings.retry,
        explicit_fields=settings.explicit_fields,
    )


__all__ = [
    "INSTANCE_FIELD_PARTITIONS",
    "INSTANCE_STATE_PARTITIONS",
    "InstanceRows",
    "InstanceSettingsScalarRecord",
    "assemble_instance_state",
    "instance_partition_rows",
    "partition_row_delta",
    "plan_initial_instance_state",
]
