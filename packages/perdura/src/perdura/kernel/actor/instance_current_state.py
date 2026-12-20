"""Pure InstanceState to bounded current-state record planning."""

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
    ActorStateCommitPlan,
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStatePartitionValues,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
)
from perdura.kernel.messaging.actor_state_partitions import (
    INSTANCE_STATE_PARTITIONS,
    ActorStatePartition,
)
from perdura.kernel.messaging.actor_state_planning import (
    ActorStatePartitionProjection,
    PartitionSegment,
    initial_partition_delta,
    plan_projected_partition_deltas,
)
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.primitive.identities import LogPosition

from .instance_state_contracts import (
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
    InstanceContextRootRecord,
    InstanceSettingsScalarRecord,
)
from .state import LOCAL_INSTANCE_ID, InstanceState


def plan_instance_state_commit(
    previous: InstanceState,
    resulting: InstanceState,
    *,
    resulting_position: LogPosition,
) -> ActorStateCommitPlan:
    return ActorStateCommitPlan(
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
        expected_position=previous.log_position,
        resulting_position=resulting_position,
        required_partitions=INSTANCE_STATE_PARTITIONS,
        partition_deltas=plan_projected_partition_deltas(
            _INSTANCE_PARTITION_PROJECTIONS,
            previous=previous,
            resulting=resulting,
        ),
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
    values = _partition_values(initial_state)
    return ActorStateInitialPlan(
        scope=MessageScope.INSTANCE,
        owner_id=owner_id,
        required_partitions=INSTANCE_STATE_PARTITIONS,
        partition_deltas=tuple(
            initial_partition_delta(
                partition=projection.partition,
                values=values[projection.partition],
            )
            for projection in _INSTANCE_PARTITION_PROJECTIONS
        ),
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


def _projection(
    contract: ActorStatePartitionDeclaration,
    read_segments: Callable[[InstanceState], tuple[PartitionSegment, ...]],
) -> ActorStatePartitionProjection[InstanceState]:
    return ActorStatePartitionProjection(
        partition=contract.partition,
        read_segments=read_segments,
    )


_INSTANCE_PARTITION_PROJECTIONS: tuple[
    ActorStatePartitionProjection[InstanceState],
    ...,
] = (
    _projection(
        INSTANCE_CONTEXT_PROVISIONING,
        lambda state: (
            INSTANCE_CONTEXT_PROVISIONING.segment(
                (*state.contexts.entries, *state.contexts.deleted)
            ),
        ),
    ),
    _projection(
        INSTANCE_CONTEXT_ROOT,
        lambda state: (
            INSTANCE_CONTEXT_ROOT.singleton_segment(
                state.contexts.personal_context_id,
                lambda identity: InstanceContextRootRecord(
                    personal_context_id=identity
                ),
            ),
        ),
    ),
    _projection(
        INSTANCE_DASHBOARD_SEEN,
        lambda state: (INSTANCE_DASHBOARD_SEEN.segment(state.dashboard_seen.records),),
    ),
    _projection(
        INSTANCE_EMAIL_BINDING,
        lambda state: (INSTANCE_EMAIL_BINDING.segment(state.gateways.email_bindings),),
    ),
    _projection(
        INSTANCE_EMAIL_CONNECTION,
        lambda state: (
            INSTANCE_EMAIL_CONNECTION.segment(state.gateways.email_connections),
        ),
    ),
    _projection(
        INSTANCE_GATEWAY_PROFILE,
        lambda state: (INSTANCE_GATEWAY_PROFILE.segment(state.gateways.profiles),),
    ),
    _projection(
        INSTANCE_GATEWAY_RUNTIME_FAILURE,
        lambda state: (
            INSTANCE_GATEWAY_RUNTIME_FAILURE.segment(state.gateways.runtime_failures),
        ),
    ),
    _projection(
        INSTANCE_GATEWAY_RUNTIME_READY,
        lambda state: (
            INSTANCE_GATEWAY_RUNTIME_READY.segment(state.gateways.runtime_ready),
        ),
    ),
    _projection(
        INSTANCE_GATEWAY_SESSION,
        lambda state: (INSTANCE_GATEWAY_SESSION.segment(state.gateways.sessions),),
    ),
    _projection(
        INSTANCE_IM_DISCOVERY,
        lambda state: (INSTANCE_IM_DISCOVERY.segment(state.gateways.im_discoveries),),
    ),
    _projection(
        INSTANCE_PLUGIN_ACTIVATION,
        lambda state: (INSTANCE_PLUGIN_ACTIVATION.segment(state.plugins.activations),),
    ),
    _projection(
        INSTANCE_PLUGIN_BINDING,
        lambda state: (INSTANCE_PLUGIN_BINDING.segment(state.plugins.bindings),),
    ),
    _projection(
        INSTANCE_PLUGIN_CONFIGURATION,
        lambda state: (
            INSTANCE_PLUGIN_CONFIGURATION.segment(
                (
                    *state.plugins.configurations,
                    *state.plugins.refused_configurations,
                )
            ),
        ),
    ),
    _projection(
        INSTANCE_PLUGIN_PACKAGE,
        lambda state: (
            INSTANCE_PLUGIN_PACKAGE.segment(
                (*state.plugins.packages, *state.plugins.refused_packages)
            ),
        ),
    ),
    _projection(
        INSTANCE_PLUGIN_SELECTION,
        lambda state: (INSTANCE_PLUGIN_SELECTION.segment(state.plugins.selections),),
    ),
    _projection(
        INSTANCE_RESOURCE,
        lambda state: (INSTANCE_RESOURCE.segment(state.resources.records),),
    ),
    _projection(
        INSTANCE_SETTINGS,
        lambda state: (
            INSTANCE_SETTINGS.singleton_segment(
                state.settings, _settings_scalar_record
            ),
        ),
    ),
    _projection(
        INSTANCE_SETTINGS_MODEL,
        lambda state: (INSTANCE_SETTINGS_MODEL.segment(state.settings.models),),
    ),
    _projection(
        INSTANCE_SETTINGS_SECRET_BINDING,
        lambda state: (
            INSTANCE_SETTINGS_SECRET_BINDING.segment(state.settings.secret_bindings),
        ),
    ),
    _projection(
        INSTANCE_SETUP,
        lambda state: (
            INSTANCE_SETUP.singleton_segment(state.setup, lambda setup: setup),
        ),
    ),
    _projection(
        INSTANCE_WEBHOOK_DELIVERY,
        lambda state: (INSTANCE_WEBHOOK_DELIVERY.segment(state.webhooks.deliveries),),
    ),
    _projection(
        INSTANCE_WEBHOOK_ENDPOINT,
        lambda state: (INSTANCE_WEBHOOK_ENDPOINT.segment(state.webhooks.endpoints),),
    ),
)

_PROJECTED = tuple(
    projection.partition for projection in _INSTANCE_PARTITION_PROJECTIONS
)
if _PROJECTED != INSTANCE_STATE_PARTITIONS:
    raise ValueError(
        "instance_current_state.py: every Instance partition needs exactly one "
        "projection, in canonical order; "
        f"projected={[partition.value for partition in _PROJECTED]!r} "
        f"required={[partition.value for partition in INSTANCE_STATE_PARTITIONS]!r}"
    )


def _partition_values(
    state: InstanceState,
) -> dict[ActorStatePartition, ActorStatePartitionValues]:
    return {
        projection.partition: projection.read_values(state)
        for projection in _INSTANCE_PARTITION_PROJECTIONS
    }


__all__ = [
    "INSTANCE_STATE_PARTITIONS",
    "InstanceSettingsScalarRecord",
    "assemble_instance_state",
    "plan_initial_instance_state",
    "plan_instance_state_commit",
]
