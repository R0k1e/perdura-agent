"""Native Context planning and recovery on the shared current-state mechanism."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TypedDict

from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.permission import PermissionConfiguration
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunState,
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.context_sections import ContextSections, assemble_sections
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.conversation_lineage import ConversationLineage
from perdura.kernel.context.current_state_contracts import (
    CONTEXT_CODE_GOAL_REVISION,
    CONTEXT_CODE_RUN_ACTIVE,
    CONTEXT_CODE_RUN_PENDING,
    CONTEXT_CODE_RUN_RECORD,
    CONTEXT_CODE_RUN_SETTLED,
    CONTEXT_COMMUNICATION_CHANNEL,
    CONTEXT_COMMUNICATION_ENDPOINT,
    CONTEXT_COMMUNICATION_MEMBERSHIP,
    CONTEXT_COMMUNICATION_MESSAGE,
    CONTEXT_COMMUNICATION_READ_CURSOR,
    CONTEXT_CONVERSATION,
    CONTEXT_CONVERSATION_INPUT,
    CONTEXT_CURRENT_OPERATION,
    CONTEXT_CURRENT_STEP,
    CONTEXT_DEFINITION_PIN,
    CONTEXT_DELEGATION,
    CONTEXT_DELIVERY,
    CONTEXT_DELIVERY_CIRCUIT,
    CONTEXT_EVENT_SUBSCRIPTION,
    CONTEXT_GROUNDED_WRITE_VERSION,
    CONTEXT_HISTORY_BLOB,
    CONTEXT_INFERENCE_ADMISSION,
    CONTEXT_INFERENCE_NOTE,
    CONTEXT_INFERENCE_TURN,
    CONTEXT_MAINTAINED_HISTORY,
    CONTEXT_METADATA,
    CONTEXT_NAMESPACE_HEAD,
    CONTEXT_NAMESPACE_VIEW,
    CONTEXT_OPERATION,
    CONTEXT_PENDING_EVENT_FIRING,
    CONTEXT_PERMISSION_RULE,
    CONTEXT_PLUGIN_BINDING,
    CONTEXT_PLUGIN_CONFIGURATION,
    CONTEXT_PLUGIN_DISABLEMENT,
    CONTEXT_PROMPT_DEFINITION,
    CONTEXT_RECLAIM_ARCHIVE,
    CONTEXT_REFERENCE,
    CONTEXT_RESOURCE,
    CONTEXT_RESOURCE_EXPORT,
    CONTEXT_RESOURCE_GRANT,
    CONTEXT_RESULT_STORE,
    CONTEXT_RUN,
    CONTEXT_RUN_CONFIGURATION,
    CONTEXT_RUN_CONFIGURATION_PART,
    CONTEXT_RUN_INBOX_DELIVERY,
    CONTEXT_RUN_INBOX_FRAME,
    CONTEXT_RUN_NAME,
    CONTEXT_SCHEDULE,
    CONTEXT_SECRET_BINDING,
    CONTEXT_SECRET_DISABLEMENT,
    CONTEXT_SECTION_ENTRY,
    CONTEXT_SECTIONS_HEAD,
    CONTEXT_SETTINGS,
    CONTEXT_STEP,
    CONTEXT_STEP_PROMPT,
    CONTEXT_WORK_ITEM,
    CONTEXT_WORKSPACE_GRANTS,
)
from perdura.kernel.context.current_state_records import (
    ContextPluginDisabled,
    ContextReclaimArchive,
    ContextSecretDisabled,
    ContextWorkspaceGrants,
)
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.events.pending_firings import PendingEventFiring
from perdura.kernel.context.held_messages import (
    MessagePinSources,
    counted_messages,
    held_view,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextMetadata,
    ContextRecord,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import (
    ContextState,
    CurrentContextState,
    StoredConfigurations,
)
from perdura.kernel.context.unread_configuration import (
    UnreadRunConfiguration,
    configuration_digest,
)
from perdura.kernel.context.work.publications import ResultStore
from perdura.kernel.context.work.records import WorkState
from perdura.kernel.delivery.models import DeliveryState
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateCommitPlan,
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStateRecordKey,
    ActorStateStoredRecord,
    actor_state_record_key,
    parse_actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStatePartitionContract
from perdura.kernel.messaging.actor_state_partitions import (
    CONTEXT_STATE_PARTITIONS,
    ActorStatePartition,
    accepts_partition_catalog,
)
from perdura.kernel.messaging.actor_state_planning import (
    ActorStatePartitionProjection,
    KeptRecord,
    PartitionSegment,
    initial_partition_delta,
    plan_projected_partition_deltas,
    prepare_projected_partition_keys,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.kernel.run.configuration_parts import (
    RunConfigurationPart,
    configuration_parts,
    restored_configurations,
    stored_configuration,
)
from perdura.kernel.run.configuration_storage import StoredRun
from perdura.kernel.run.inbox_models import RunInboxState
from perdura.kernel.run.maintenance_round import MaintainedContextHistory
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunNameEntry, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.step_storage import StoredStepProjection
from perdura.primitive.identities import LogPosition, MessageId, RunId
from pydantic import BaseModel


def _metadata(record: ContextRecord) -> ContextMetadata:
    return ContextMetadata.model_validate(
        record.model_dump(mode="python", exclude={"declarations"})
    )


def _conversation(
    materialization: ActorCurrentStateMaterialization,
) -> ConversationLineage:
    lineages = CONTEXT_CONVERSATION.payloads(materialization)
    if len(lineages) > 1:
        raise ValueError("A Context has one conversation lineage")
    return lineages[0] if lineages else ConversationLineage()


def _namespace_head(
    materialization: ActorCurrentStateMaterialization,
) -> NamespaceLineageEntry | None:
    heads = CONTEXT_NAMESPACE_HEAD.payloads(materialization)
    if len(heads) > 1:
        raise ValueError("A Context has at most one namespace head")
    return heads[0] if heads else None


def _configuration_key(configuration: ResolvedContext) -> ActorStateRecordKey:
    return actor_state_record_key(configuration_digest(configuration))


def _configuration_segment(state: ContextState) -> PartitionSegment:
    configurations = state.run_configurations()

    def payload(index: int) -> BaseModel:
        configuration = configurations[index]
        if isinstance(configuration, UnreadRunConfiguration):
            return KeptRecord(record_key=_configuration_key(configuration))
        return stored_configuration(configuration)

    return PartitionSegment(
        context=(),
        members=configurations,
        key_at=lambda index: _configuration_key(configurations[index]),
        payload_at=payload,
    )


def _configuration_part_segment(state: ContextState) -> PartitionSegment:
    """The parts the store holds, then those only newer configurations name."""

    stored = state.stored_configurations
    held = {part.record_key for part in stored.parts}
    added = tuple(
        part
        for part in configuration_parts(
            item
            for item in state.run_configurations()
            if configuration_digest(item) not in stored.digests
        )
        if actor_state_record_key(part.sha256) not in held
    )
    members: tuple[KeptRecord | RunConfigurationPart, ...] = (*stored.parts, *added)

    def key(index: int) -> ActorStateRecordKey:
        member = members[index]
        return (
            member.record_key
            if isinstance(member, KeptRecord)
            else actor_state_record_key(member.sha256)
        )

    return PartitionSegment(
        context=(),
        members=members,
        key_at=key,
        payload_at=lambda index: members[index],
    )


def _run_configurations(
    materialization: ActorCurrentStateMaterialization,
    runs: tuple[StoredRun, ...],
    admissions: tuple[InferenceAdmission, ...],
) -> tuple[StoredConfigurations, dict[str, ResolvedContext]]:
    """The configurations as stored, and what each Run holds of its own.

    A configuration that was not read stands as its identity. An ended Run may
    name one its store lost: only a read of that one fails.
    """

    read = restored_configurations(
        CONTEXT_RUN_CONFIGURATION.payloads(materialization),
        CONTEXT_RUN_CONFIGURATION_PART.payloads(materialization),
    )
    sizes = {run.configuration_ref.sha256: run.configuration_ref.size for run in runs}
    sizes.update(
        {
            admission.configuration_ref.sha256: admission.configuration_ref.size
            for admission in admissions
        }
    )
    stored: dict[str, ResolvedContext] = {}
    for key in materialization.record_keys(CONTEXT_RUN_CONFIGURATION.partition):
        (digest,) = parse_actor_state_record_key(key)
        stored[digest] = read.get(digest) or UnreadRunConfiguration.named(
            digest, sizes.get(digest)
        )
    held = dict(stored)
    native_aliases = {
        admission.origin.run_id
        for admission in admissions
        if admission.lifecycle is not None and admission.origin.run_id is not None
    }
    for run in runs:
        digest = run.configuration_ref.sha256
        if (
            digest not in read
            and run.phase not in SETTLED_RUN_PHASES
            and run.invocation.run_id not in native_aliases
        ):
            raise ValueError(
                "Persisted Run configurations must match their Run references"
            )
        if digest not in held:
            held[digest] = UnreadRunConfiguration.named(digest, sizes[digest])
    for admission in admissions:
        digest = admission.configuration_ref.sha256
        if (
            admission.lifecycle is not None
            and admission.lifecycle.phase is InferencePhase.QUEUED
            and digest not in read
        ):
            raise ValueError(
                "Active Inference configurations must match their admission references"
            )
    return (
        StoredConfigurations(
            records=tuple(stored.values()),
            digests=frozenset(stored),
            parts=tuple(
                KeptRecord(record_key=key)
                for key in materialization.record_keys(
                    CONTEXT_RUN_CONFIGURATION_PART.partition
                )
            ),
        ),
        held,
    )


CONTEXT_PARTITION_PROJECTIONS: tuple[
    ActorStatePartitionProjection[ContextState], ...
] = tuple(
    sorted(
        (
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_COMMUNICATION_ENDPOINT.partition,
                read_segments=lambda state: (
                    CONTEXT_COMMUNICATION_ENDPOINT.segment(
                        state.communication.endpoints
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_COMMUNICATION_CHANNEL.partition,
                read_segments=lambda state: (
                    CONTEXT_COMMUNICATION_CHANNEL.segment(state.communication.channels),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_COMMUNICATION_MEMBERSHIP.partition,
                read_segments=lambda state: (
                    CONTEXT_COMMUNICATION_MEMBERSHIP.segment(
                        state.communication.memberships
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_COMMUNICATION_MESSAGE.partition,
                # A current view holds some Messages; only the complete state
                # plans their records, so none is dropped or renumbered.
                read_segments=lambda state: (
                    CONTEXT_COMMUNICATION_MESSAGE.segment(
                        state.communication.all_messages()
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_COMMUNICATION_READ_CURSOR.partition,
                read_segments=lambda state: (
                    CONTEXT_COMMUNICATION_READ_CURSOR.segment(
                        state.communication.channel_read_cursors
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_DELIVERY.partition,
                read_segments=lambda state: (
                    CONTEXT_DELIVERY.segment(state.delivery.deliveries),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_DELIVERY_CIRCUIT.partition,
                read_segments=lambda state: (
                    CONTEXT_DELIVERY_CIRCUIT.segment(state.delivery.circuit_breakers),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_DEFINITION_PIN.partition,
                read_segments=lambda state: (
                    CONTEXT_DEFINITION_PIN.segment(state.definition_pins),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_METADATA.partition,
                read_segments=lambda state: (
                    CONTEXT_METADATA.singleton_segment(state.record, _metadata),
                ),
            ),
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
                    CONTEXT_PLUGIN_BINDING.segment(
                        state.record.declarations.plugin_bindings
                    ),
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
                    CONTEXT_SECRET_BINDING.segment(
                        state.record.declarations.secret_bindings
                    ),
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
                partition=CONTEXT_RESOURCE_GRANT.partition,
                read_segments=lambda state: (
                    CONTEXT_RESOURCE_GRANT.segment(
                        state.record.declarations.resource_grants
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
                partition=CONTEXT_STEP.partition,
                read_segments=lambda state: (
                    CONTEXT_STEP.derived_segment(
                        (),
                        state.steps,
                        StoredStepProjection.from_step,
                        key_of=lambda step: actor_state_record_key(step.step_id),
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CURRENT_STEP.partition,
                read_segments=lambda state: (
                    CONTEXT_CURRENT_STEP.segment(state.current_steps),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_GROUNDED_WRITE_VERSION.partition,
                read_segments=lambda state: (
                    CONTEXT_GROUNDED_WRITE_VERSION.segment(
                        state.grounded_write_versions
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CURRENT_OPERATION.partition,
                read_segments=lambda state: (
                    CONTEXT_CURRENT_OPERATION.segment(
                        state.current_operations.operations
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RUN_NAME.partition,
                read_segments=lambda state: (
                    CONTEXT_RUN_NAME.segment(state.run_names),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CONVERSATION.partition,
                read_segments=lambda state: (
                    CONTEXT_CONVERSATION.segment(
                        ()
                        if state.conversation == ConversationLineage()
                        else (state.conversation,)
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_NAMESPACE_HEAD.partition,
                read_segments=lambda state: (
                    CONTEXT_NAMESPACE_HEAD.segment(
                        () if state.namespace_head is None else (state.namespace_head,)
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_MAINTAINED_HISTORY.partition,
                read_segments=lambda state: (
                    CONTEXT_MAINTAINED_HISTORY.segment(
                        ()
                        if state.maintained_history is None
                        else (state.maintained_history,)
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CODE_GOAL_REVISION.partition,
                read_segments=lambda state: (
                    CONTEXT_CODE_GOAL_REVISION.segment(
                        (state.code_runs.goal_revision,)
                        if state.code_runs.uses_stored_goal_revision
                        else (),
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CODE_RUN_PENDING.partition,
                read_segments=lambda state: (
                    CONTEXT_CODE_RUN_PENDING.segment(state.code_runs.pending),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CODE_RUN_ACTIVE.partition,
                read_segments=lambda state: (
                    CONTEXT_CODE_RUN_ACTIVE.segment(state.code_runs.running),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CODE_RUN_SETTLED.partition,
                read_segments=lambda state: (
                    CONTEXT_CODE_RUN_SETTLED.segment(state.code_runs.settled),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CODE_RUN_RECORD.partition,
                read_segments=lambda state: (
                    CONTEXT_CODE_RUN_RECORD.segment(state.code_runs.records),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_INFERENCE_TURN.partition,
                read_segments=lambda state: (
                    CONTEXT_INFERENCE_TURN.segment(state.code_runs.turns),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_INFERENCE_ADMISSION.partition,
                read_segments=lambda state: (
                    CONTEXT_INFERENCE_ADMISSION.segment(state.code_runs.admissions),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_INFERENCE_NOTE.partition,
                read_segments=lambda state: (
                    CONTEXT_INFERENCE_NOTE.segment(state.code_runs.notes),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_NAMESPACE_VIEW.partition,
                read_segments=lambda state: (
                    CONTEXT_NAMESPACE_VIEW.segment(
                        ()
                        if state.code_runs.namespace_view is None
                        else (state.code_runs.namespace_view,)
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_DELEGATION.partition,
                read_segments=lambda state: (
                    CONTEXT_DELEGATION.segment(state.delegations),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RECLAIM_ARCHIVE.partition,
                read_segments=lambda state: (
                    CONTEXT_RECLAIM_ARCHIVE.segment(
                        (ContextReclaimArchive(),)
                        if state.reclaimed_close_archived
                        else ()
                    ),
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
                partition=CONTEXT_SECTIONS_HEAD.partition,
                read_segments=lambda state: (
                    CONTEXT_SECTIONS_HEAD.segment(
                        ()
                        if state.context_sections == ContextSections()
                        else (state.context_sections.head,)
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_SECTION_ENTRY.partition,
                read_segments=lambda state: (
                    CONTEXT_SECTION_ENTRY.segment(
                        state.context_sections.stored_entries()
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RESULT_STORE.partition,
                read_segments=lambda state: (
                    CONTEXT_RESULT_STORE.segment((state.results,)),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_WORK_ITEM.partition,
                read_segments=lambda state: (
                    CONTEXT_WORK_ITEM.segment(state.work.items),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_SCHEDULE.partition,
                read_segments=lambda state: (
                    CONTEXT_SCHEDULE.segment(state.schedules.schedules),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_OPERATION.partition,
                read_segments=lambda state: (
                    CONTEXT_OPERATION.segment(state.operations.operations),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_HISTORY_BLOB.partition,
                read_segments=lambda state: (
                    CONTEXT_HISTORY_BLOB.segment(state.history_blobs),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_STEP_PROMPT.partition,
                read_segments=lambda state: (
                    CONTEXT_STEP_PROMPT.segment(state.step_prompts.records),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_PROMPT_DEFINITION.partition,
                read_segments=lambda state: (
                    CONTEXT_PROMPT_DEFINITION.segment(state.prompt_definitions.records),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RUN_INBOX_FRAME.partition,
                read_segments=lambda state: (
                    CONTEXT_RUN_INBOX_FRAME.segment(state.inbox.frames),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RUN_INBOX_DELIVERY.partition,
                read_segments=lambda state: (
                    CONTEXT_RUN_INBOX_DELIVERY.segment(state.inbox.deliveries),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_PENDING_EVENT_FIRING.partition,
                read_segments=lambda state: (
                    CONTEXT_PENDING_EVENT_FIRING.segment(state.pending_event_firings),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_EVENT_SUBSCRIPTION.partition,
                read_segments=lambda state: (
                    CONTEXT_EVENT_SUBSCRIPTION.segment(state.events.subscriptions),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_CONVERSATION_INPUT.partition,
                read_segments=lambda state: (
                    CONTEXT_CONVERSATION_INPUT.segment(state.conversation_inputs),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RUN.partition,
                read_segments=lambda state: (
                    CONTEXT_RUN.derived_segment(
                        (),
                        state.runs,
                        StoredRun.from_run,
                        key_of=lambda run: actor_state_record_key(
                            run.invocation.run_id
                        ),
                    ),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RUN_CONFIGURATION.partition,
                read_segments=lambda state: (_configuration_segment(state),),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RUN_CONFIGURATION_PART.partition,
                read_segments=lambda state: (_configuration_part_segment(state),),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RESOURCE_EXPORT.partition,
                read_segments=lambda state: (
                    CONTEXT_RESOURCE_EXPORT.segment(state.resources.export_heads),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_RESOURCE.partition,
                read_segments=lambda state: (
                    CONTEXT_RESOURCE.segment(state.resources.records),
                ),
            ),
            ActorStatePartitionProjection[ContextState](
                partition=CONTEXT_REFERENCE.partition,
                read_segments=lambda state: (
                    CONTEXT_REFERENCE.segment(state.references),
                ),
            ),
        ),
        key=lambda projection: projection.partition.value,
    )
)
if (
    tuple(projection.partition for projection in CONTEXT_PARTITION_PROJECTIONS)
    != CONTEXT_STATE_PARTITIONS
):
    raise ValueError("Every Context partition requires one current-state projection")


def prepare_context_state_keys(state: ContextState) -> None:
    prepare_projected_partition_keys(CONTEXT_PARTITION_PROJECTIONS, state)


_DEFERRED_NATIVE_PARTITIONS = frozenset(
    {
        CONTEXT_MAINTAINED_HISTORY.partition,
        CONTEXT_CODE_GOAL_REVISION.partition,
        CONTEXT_CODE_RUN_ACTIVE.partition,
        CONTEXT_CODE_RUN_PENDING.partition,
        CONTEXT_CODE_RUN_SETTLED.partition,
        CONTEXT_CODE_RUN_RECORD.partition,
        CONTEXT_INFERENCE_NOTE.partition,
        CONTEXT_INFERENCE_TURN.partition,
        CONTEXT_INFERENCE_ADMISSION.partition,
        CONTEXT_NAMESPACE_VIEW.partition,
        CONTEXT_RECLAIM_ARCHIVE.partition,
        CONTEXT_DELEGATION.partition,
        CONTEXT_WORKSPACE_GRANTS.partition,
        CONTEXT_SECTIONS_HEAD.partition,
        CONTEXT_SECTION_ENTRY.partition,
        CONTEXT_RUN_CONFIGURATION_PART.partition,
    }
)


def plan_initial_context_state(state: ContextState) -> ActorStateInitialPlan:
    if state.log_position != 0:
        raise ValueError("Initial Context state must precede its first Message")
    deltas = tuple(
        initial_partition_delta(partition=projection.partition, values=values)
        for projection in CONTEXT_PARTITION_PROJECTIONS
        if (values := projection.read_values(state))
        or projection.partition not in _DEFERRED_NATIVE_PARTITIONS
    )
    return ActorStateInitialPlan(
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(state.record.context_id)),
        required_partitions=tuple(delta.partition for delta in deltas),
        partition_deltas=deltas,
    )


def plan_context_state_commit(
    previous: ContextState,
    resulting: ContextState,
    *,
    resulting_position: LogPosition,
    owner_id: ActorStateOwnerId,
) -> ActorStateCommitPlan:
    if (
        str(previous.record.context_id) != owner_id
        or str(resulting.record.context_id) != owner_id
    ):
        raise ValueError("Persisted Context owner cannot change during a commit")
    return ActorStateCommitPlan(
        scope=MessageScope.CONTEXT,
        owner_id=owner_id,
        expected_position=previous.log_position,
        resulting_position=resulting_position,
        required_partitions=CONTEXT_STATE_PARTITIONS,
        partition_deltas=plan_projected_partition_deltas(
            CONTEXT_PARTITION_PROJECTIONS,
            previous=previous,
            resulting=resulting,
        ),
    )


def _hydrate_steps(
    stored: tuple[StoredStepProjection, ...],
) -> tuple[StepProjection, ...]:
    result: list[StepProjection] = []
    previous: dict[RunId, tuple[MessageId, StepExecutionRecord]] = {}

    def resolve(run_id: RunId, base: MessageId) -> StepExecutionRecord:
        prior = previous.get(run_id)
        if prior is None or prior[0] != base:
            raise ValueError(
                "Stored Step delta must reference its previous Run capture"
            )
        return prior[1]

    for item in stored:
        step = item.hydrate(partial(resolve, item.run_id))
        result.append(step)
        if step.terminal_message_id is not None and step.execution is not None:
            previous[step.run_id] = step.terminal_message_id, step.execution
    return tuple(result)


# Partitions only a read of history needs. A Context opens without them; the
# current partitions hold the Steps and Operations current state uses.
CONTEXT_HISTORY_PARTITIONS = (
    CONTEXT_HISTORY_BLOB.partition,
    CONTEXT_OPERATION.partition,
    CONTEXT_PROMPT_DEFINITION.partition,
    CONTEXT_STEP.partition,
    CONTEXT_STEP_PROMPT.partition,
)


def read_context_metadata(
    materialization: ActorCurrentStateMaterialization,
) -> ContextMetadata:
    root = materialization.root
    if root is None or root.scope is not MessageScope.CONTEXT:
        raise ValueError("Current-state root does not describe a Context")
    metadata = CONTEXT_METADATA.singleton(materialization)
    # A Context with no ended refusal or native control target records no
    # such evidence. Older stores also predate the separate Inference target,
    # and omit the cancel revision; no CodeRun running in a previous Host
    # survives restart, so new claims start at the current control revision.
    absent = set(ContextMetadata.model_fields) - metadata.model_fields_set
    if absent - {"refusals_ended_at", "control_inference_id", "last_cancel_revision"}:
        raise ValueError("Persisted Context metadata must have the exact current shape")
    if str(metadata.context_id) != root.owner_id:
        raise ValueError("Context metadata identity differs from its persisted owner")
    return metadata


def metadata_only_partitions() -> tuple[ActorStatePartition, ...]:
    """The partitions an admission read leaves unread: all but the metadata."""

    return tuple(
        sorted(
            set(CONTEXT_STATE_PARTITIONS) - {CONTEXT_METADATA.partition},
            key=lambda item: item.value,
        )
    )


def admit_context_metadata(materialization: ActorCurrentStateMaterialization) -> None:
    """Admit a Context store from its sealed root and its metadata alone.

    Host start reads this much of every Context. The remaining partitions are
    decoded and checked when the Context opens, and an owner that finds them
    unreadable is unavailable by itself, so the store's size never enters
    startup.
    """

    root = materialization.root
    if root is None:
        raise ValueError("Context current-state root is required")
    if root.scope is not MessageScope.CONTEXT:
        raise ValueError("Current-state root does not describe a Context")
    if materialization.omitted_partitions != tuple(
        partition
        for partition in metadata_only_partitions()
        if partition in {descriptor.partition for descriptor in root.partitions}
    ):
        raise ValueError("Context admission reads only the metadata partition")
    partitions = tuple(descriptor.partition for descriptor in root.partitions)
    if not accepts_partition_catalog(partitions, CONTEXT_STATE_PARTITIONS):
        raise ValueError("Context current-state partitions do not match this format")
    read_context_metadata(materialization)


class _CurrentFields(TypedDict):
    log_position: LogPosition
    record: ContextRecord
    reclaimed_close_archived: bool
    workspace_grants: tuple[AlwaysAllowEntry, ...]
    conversation_inputs: tuple[ContextConversationInput, ...]
    runs: tuple[RunRecord, ...]
    stored_configurations: StoredConfigurations
    namespace_head: NamespaceLineageEntry | None
    conversation: ConversationLineage
    run_names: tuple[RunNameEntry, ...]
    code_runs: CodeRunState
    maintained_history: MaintainedContextHistory | None
    context_sections: ContextSections
    events: EventState
    pending_event_firings: tuple[PendingEventFiring, ...]
    inbox: RunInboxState
    results: ResultStore
    work: WorkState
    delegations: tuple[DelegationRecord, ...]
    schedules: ScheduleState
    communication: CommunicationState
    delivery: DeliveryState
    definition_pins: tuple[ContextDefinitionPin, ...]
    references: tuple[ReferenceRecord, ...]
    resources: ResourceState
    grounded_write_versions: tuple[GroundedWriteVersion, ...]


def _current_fields(
    materialization: ActorCurrentStateMaterialization,
) -> _CurrentFields:
    root = materialization.root
    if root is None:
        raise ValueError(
            "Context current-state root is required; provision it explicitly"
        )
    if root.scope is not MessageScope.CONTEXT:
        raise ValueError("Current-state root does not describe a Context")
    partitions = tuple(descriptor.partition for descriptor in root.partitions)
    if not accepts_partition_catalog(partitions, CONTEXT_STATE_PARTITIONS):
        raise ValueError("Context current-state partitions do not match this format")
    metadata = read_context_metadata(materialization)
    declarations = ContextDeclarations(
        settings=CONTEXT_SETTINGS.singleton(materialization),
        resource_grants=CONTEXT_RESOURCE_GRANT.payloads(materialization),
        plugin_bindings=CONTEXT_PLUGIN_BINDING.payloads(materialization),
        plugin_configurations=CONTEXT_PLUGIN_CONFIGURATION.payloads(materialization),
        disabled_plugins=tuple(
            item.name for item in CONTEXT_PLUGIN_DISABLEMENT.payloads(materialization)
        ),
        secret_bindings=CONTEXT_SECRET_BINDING.payloads(materialization),
        disabled_secrets=tuple(
            item.name for item in CONTEXT_SECRET_DISABLEMENT.payloads(materialization)
        ),
        permissions=PermissionConfiguration(
            rules=CONTEXT_PERMISSION_RULE.payloads(materialization),
        ),
    )
    if any(
        rule.owner_context_id != metadata.context_id
        for rule in declarations.permissions.rules
    ):
        raise ValueError("Persisted permission rule belongs to another Context")
    stored_runs = CONTEXT_RUN.payloads(materialization)
    admissions = CONTEXT_INFERENCE_ADMISSION.payloads(materialization)
    stored_configurations, configurations = _run_configurations(
        materialization, stored_runs, admissions
    )
    claims = CONTEXT_CODE_RUN_ACTIVE.payloads(materialization)
    return {
        "log_position": root.position,
        "record": ContextRecord(
            **metadata.model_dump(mode="python"), declarations=declarations
        ),
        "reclaimed_close_archived": bool(
            CONTEXT_RECLAIM_ARCHIVE.payloads(materialization)
        ),
        "workspace_grants": tuple(
            entry
            for grants in CONTEXT_WORKSPACE_GRANTS.payloads(materialization)
            for entry in grants.entries
        ),
        "conversation_inputs": CONTEXT_CONVERSATION_INPUT.payloads(materialization),
        "runs": tuple(
            run.hydrate(configurations[run.configuration_ref.sha256])
            for run in stored_runs
        ),
        "stored_configurations": stored_configurations,
        "namespace_head": _namespace_head(materialization),
        "conversation": _conversation(materialization),
        "run_names": CONTEXT_RUN_NAME.payloads(materialization),
        "maintained_history": next(
            iter(CONTEXT_MAINTAINED_HISTORY.payloads(materialization)), None
        ),
        "context_sections": assemble_sections(
            next(iter(CONTEXT_SECTIONS_HEAD.payloads(materialization)), None),
            CONTEXT_SECTION_ENTRY.payloads(materialization),
        ),
        "code_runs": CodeRunState(
            goal_revision=(
                CONTEXT_CODE_GOAL_REVISION.singleton(materialization)
                if CONTEXT_CODE_GOAL_REVISION.partition in partitions
                else CodeGoalRevision(value=materialization.context_goal_revision)
            ),
            uses_stored_goal_revision=CONTEXT_CODE_GOAL_REVISION.partition
            in partitions,
            pending=CONTEXT_CODE_RUN_PENDING.payloads(materialization),
            running=claims,
            settled=CONTEXT_CODE_RUN_SETTLED.payloads(materialization),
            notes=tuple(
                sorted(
                    CONTEXT_INFERENCE_NOTE.payloads(materialization),
                    key=lambda note: note.at,
                )
            ),
            namespace_view=next(
                iter(CONTEXT_NAMESPACE_VIEW.payloads(materialization)), None
            ),
            records=tuple(
                sorted(
                    CONTEXT_CODE_RUN_RECORD.payloads(materialization),
                    key=lambda record: record.seq,
                )
            ),
            turns=tuple(
                sorted(
                    CONTEXT_INFERENCE_TURN.payloads(materialization),
                    key=lambda turn: turn.seq,
                )
            ),
            admissions=admissions,
        ),
        "pending_event_firings": CONTEXT_PENDING_EVENT_FIRING.payloads(materialization),
        "events": EventState(
            subscriptions=CONTEXT_EVENT_SUBSCRIPTION.payloads(materialization)
        ),
        "inbox": RunInboxState(
            frames=CONTEXT_RUN_INBOX_FRAME.payloads(materialization),
            deliveries=CONTEXT_RUN_INBOX_DELIVERY.payloads(materialization),
        ),
        "results": (
            CONTEXT_RESULT_STORE.singleton(materialization)
            if CONTEXT_RESULT_STORE.partition in partitions
            else ResultStore()
        ),
        "work": WorkState(items=CONTEXT_WORK_ITEM.payloads(materialization)),
        "delegations": CONTEXT_DELEGATION.payloads(materialization),
        "schedules": ScheduleState(
            schedules=CONTEXT_SCHEDULE.payloads(materialization)
        ),
        "communication": _communication(materialization),
        "delivery": DeliveryState(
            deliveries=CONTEXT_DELIVERY.payloads(materialization),
            circuit_breakers=CONTEXT_DELIVERY_CIRCUIT.payloads(materialization),
        ),
        "definition_pins": CONTEXT_DEFINITION_PIN.payloads(materialization),
        "references": CONTEXT_REFERENCE.payloads(materialization),
        "grounded_write_versions": CONTEXT_GROUNDED_WRITE_VERSION.payloads(
            materialization
        ),
        "resources": ResourceState(
            scope=ResourceScope.CONTEXT,
            records=CONTEXT_RESOURCE.payloads(materialization),
            export_heads=CONTEXT_RESOURCE_EXPORT.payloads(materialization),
        ),
    }


def _communication(
    materialization: ActorCurrentStateMaterialization,
) -> CommunicationState:
    """The communication slice; a read of some Messages makes a current view."""

    communication = CommunicationState(
        endpoints=CONTEXT_COMMUNICATION_ENDPOINT.payloads(materialization),
        channels=CONTEXT_COMMUNICATION_CHANNEL.payloads(materialization),
        memberships=CONTEXT_COMMUNICATION_MEMBERSHIP.payloads(materialization),
        messages=CONTEXT_COMMUNICATION_MESSAGE.payloads(materialization),
        channel_read_cursors=CONTEXT_COMMUNICATION_READ_CURSOR.payloads(
            materialization
        ),
    )
    partition = CONTEXT_COMMUNICATION_MESSAGE.partition
    if not any(
        partial.partition is partition for partial in materialization.partial_partitions
    ):
        return communication
    records = materialization.records_for_partition(partition)
    return held_view(
        communication,
        {
            record.ordinal: message
            for record, message in zip(records, communication.messages, strict=True)
        },
        stored=frozenset(
            MessageId(parse_actor_state_record_key(key)[0])
            for key in materialization.record_keys(partition)
        ),
        counted=counted_messages(
            next(iter(CONTEXT_NAMESPACE_VIEW.payloads(materialization)), None)
        ),
    )


def message_pin_sources(
    records_of: Callable[[ActorStatePartition], tuple[ActorStateStoredRecord, ...]],
) -> MessagePinSources:
    """The Message pins of stored current records: what `ContextState` names.

    A store reads these before it selects the Messages a Context opens with;
    `ContextState.message_pin_sources` names the same records once assembled.
    """

    def decoded[PayloadT: BaseModel](
        contract: ActorStatePartitionContract[PayloadT],
    ) -> tuple[PayloadT, ...]:
        return tuple(
            contract.decode_record(record) for record in records_of(contract.partition)
        )

    return MessagePinSources(
        conversation_inputs=decoded(CONTEXT_CONVERSATION_INPUT),
        deliveries=decoded(CONTEXT_DELIVERY),
        current_operations=decoded(CONTEXT_CURRENT_OPERATION),
        permission_rules=decoded(CONTEXT_PERMISSION_RULE),
        work_items=decoded(CONTEXT_WORK_ITEM),
        delegations=decoded(CONTEXT_DELEGATION),
        runs=decoded(CONTEXT_RUN),
        admissions=decoded(CONTEXT_INFERENCE_ADMISSION),
        pending_code_runs=decoded(CONTEXT_CODE_RUN_PENDING),
        settled_code_runs=decoded(CONTEXT_CODE_RUN_SETTLED),
        read_cursors=decoded(CONTEXT_COMMUNICATION_READ_CURSOR),
        namespace_view=next(iter(decoded(CONTEXT_NAMESPACE_VIEW)), None),
        permission_goal_epoch=next(
            (metadata.permission_goal_epoch for metadata in decoded(CONTEXT_METADATA)),
            None,
        ),
    )


def assemble_current_context_state(
    materialization: ActorCurrentStateMaterialization,
) -> CurrentContextState:
    """Assemble what a Context opens with: current state, without its history."""

    if materialization.omitted_partitions != CONTEXT_HISTORY_PARTITIONS:
        raise ValueError("Current Context state is read without its history")
    return CurrentContextState(
        **_current_fields(materialization),
        steps=CONTEXT_CURRENT_STEP.payloads(materialization),
        operations=NativeOperationState(
            operations=CONTEXT_CURRENT_OPERATION.payloads(materialization)
        ),
    )


def assemble_context_state(
    materialization: ActorCurrentStateMaterialization,
) -> ContextState:
    """Assemble the complete state: current state and its whole history."""

    if materialization.omitted_partitions:
        raise ValueError("Complete Context state requires its whole history")
    history_blobs = CONTEXT_HISTORY_BLOB.payloads(materialization)
    registered_blobs = frozenset(history_blobs)
    operations = CONTEXT_OPERATION.payloads(materialization)
    if any(
        operation.value_ref is not None
        and operation.value_ref.blob not in registered_blobs
        for operation in operations
    ):
        raise ValueError("Persisted syscall result has no Context history Resource pin")
    state = ContextState(
        **_current_fields(materialization),
        steps=_hydrate_steps(CONTEXT_STEP.payloads(materialization)),
        operations=NativeOperationState(operations=operations),
        history_blobs=history_blobs,
        step_prompts=StepPromptState(
            records=CONTEXT_STEP_PROMPT.payloads(materialization)
        ),
        prompt_definitions=PromptDefinitionState(
            records=CONTEXT_PROMPT_DEFINITION.payloads(materialization)
        ),
    )
    if state.current_steps != CONTEXT_CURRENT_STEP.payloads(
        materialization
    ) or state.current_operations.operations != CONTEXT_CURRENT_OPERATION.payloads(
        materialization
    ):
        raise ValueError("Stored current Steps or Operations differ from history")
    return state
