"""The Context's declarations and authorizations."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.context_resources import ContextResourceGrant
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import ObjectPermissionRule
from perdura.kernel.context.current_state_records import (
    ContextPluginDisabled,
    ContextSecretDisabled,
    ContextWorkspaceGrants,
)
from perdura.kernel.context.models import (
    ContextDefinitionPin,
    ContextPluginConfiguration,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.kernel.messaging.json_codec import canonical_model_json
from pydantic import BaseModel


def _policy_key(record: BaseModel) -> ActorStateRecordKey:
    return actor_state_record_key(
        sha256(canonical_model_json(record).encode("utf-8")).hexdigest()
    )


CONTEXT_SETTINGS = singleton_partition_contract(
    ActorStatePartition.CONTEXT_SETTINGS, ExecutionSettings
)

CONTEXT_PLUGIN_BINDING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PLUGIN_BINDING,
    PluginBinding,
    lambda item: actor_state_record_key(str(item.name)),
)

CONTEXT_PLUGIN_CONFIGURATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PLUGIN_CONFIGURATION,
    ContextPluginConfiguration,
    lambda item: actor_state_record_key(str(item.name)),
)

CONTEXT_PLUGIN_DISABLEMENT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PLUGIN_DISABLEMENT,
    ContextPluginDisabled,
    lambda item: actor_state_record_key(str(item.name)),
)

CONTEXT_SECRET_BINDING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SECRET_BINDING,
    InstanceSecretBinding,
    lambda item: actor_state_record_key(str(item.name)),
)

CONTEXT_SECRET_DISABLEMENT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SECRET_DISABLEMENT,
    ContextSecretDisabled,
    lambda item: actor_state_record_key(str(item.name)),
)

CONTEXT_PERMISSION_RULE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PERMISSION_RULE,
    ObjectPermissionRule,
    lambda item: actor_state_record_key(item.id),
)

CONTEXT_RESOURCE_GRANT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RESOURCE_GRANT,
    ContextResourceGrant,
    _policy_key,
)

CONTEXT_WORKSPACE_GRANTS = singleton_partition_contract(
    ActorStatePartition.CONTEXT_WORKSPACE_GRANTS, ContextWorkspaceGrants
)

CONTEXT_DEFINITION_PIN = keyed_partition_contract(
    ActorStatePartition.CONTEXT_DEFINITION_PIN,
    ContextDefinitionPin,
    lambda item: actor_state_record_key(
        str(item.name), str(item.version), str(item.content_digest)
    ),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_SETTINGS,
    CONTEXT_PLUGIN_BINDING,
    CONTEXT_PLUGIN_CONFIGURATION,
    CONTEXT_PLUGIN_DISABLEMENT,
    CONTEXT_SECRET_BINDING,
    CONTEXT_SECRET_DISABLEMENT,
    CONTEXT_PERMISSION_RULE,
    CONTEXT_RESOURCE_GRANT,
    CONTEXT_WORKSPACE_GRANTS,
    CONTEXT_DEFINITION_PIN,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_SETTINGS.partition,
        read_segments=lambda state: (
            CONTEXT_SETTINGS.singleton_segment(
                state.record.declarations.settings, lambda value: value
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_PLUGIN_BINDING.partition,
        read_segments=lambda state: (
            CONTEXT_PLUGIN_BINDING.segment(state.record.declarations.plugin_bindings),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_PLUGIN_CONFIGURATION.partition,
        read_segments=lambda state: (
            CONTEXT_PLUGIN_CONFIGURATION.segment(
                state.record.declarations.plugin_configurations
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_PLUGIN_DISABLEMENT.partition,
        read_segments=lambda state: (
            CONTEXT_PLUGIN_DISABLEMENT.derived_segment(
                (),
                state.record.declarations.disabled_plugins,
                lambda name: ContextPluginDisabled(name=name),
                key_of=actor_state_record_key,
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_SECRET_BINDING.partition,
        read_segments=lambda state: (
            CONTEXT_SECRET_BINDING.segment(state.record.declarations.secret_bindings),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_SECRET_DISABLEMENT.partition,
        read_segments=lambda state: (
            CONTEXT_SECRET_DISABLEMENT.derived_segment(
                (),
                state.record.declarations.disabled_secrets,
                lambda name: ContextSecretDisabled(name=name),
                key_of=actor_state_record_key,
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_PERMISSION_RULE.partition,
        read_segments=lambda state: (
            CONTEXT_PERMISSION_RULE.segment(
                state.record.declarations.permissions.rules
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RESOURCE_GRANT.partition,
        read_segments=lambda state: (
            CONTEXT_RESOURCE_GRANT.segment(state.record.declarations.resource_grants),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_WORKSPACE_GRANTS.partition,
        read_segments=lambda state: (
            CONTEXT_WORKSPACE_GRANTS.segment(
                (ContextWorkspaceGrants(entries=state.workspace_grants),)
                if state.workspace_grants
                else ()
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_DEFINITION_PIN.partition,
        read_segments=lambda state: (
            CONTEXT_DEFINITION_PIN.segment(state.definition_pins),
        ),
    ),
)
