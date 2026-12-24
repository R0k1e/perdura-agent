"""Native Context planning and recovery on the shared current-state mechanism."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TypedDict

from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.permission import PermissionConfiguration
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunState,
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.context_sections import ContextSections, assemble_sections
from perdura.kernel.context.conversation_lineage import ConversationLineage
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
from perdura.kernel.context.partitions.catalog import CONTEXT_PARTITION_PROJECTIONS
from perdura.kernel.context.partitions.channel import (
    CONTEXT_COMMUNICATION_CHANNEL,
    CONTEXT_COMMUNICATION_ENDPOINT,
    CONTEXT_COMMUNICATION_MEMBERSHIP,
    CONTEXT_COMMUNICATION_READ_CURSOR,
)
from perdura.kernel.context.partitions.code_run import (
    CONTEXT_CODE_RUN_ACTIVE,
    CONTEXT_CODE_RUN_ARCHIVE,
    CONTEXT_CODE_RUN_PENDING,
    CONTEXT_CODE_RUN_RECORD,
    CONTEXT_CODE_RUN_SETTLED,
)
from perdura.kernel.context.partitions.configuration import (
    CONTEXT_RUN_CONFIGURATION,
    CONTEXT_RUN_CONFIGURATION_PART,
)
from perdura.kernel.context.partitions.declaration import (
    CONTEXT_DEFINITION_PIN,
    CONTEXT_PERMISSION_RULE,
    CONTEXT_PLUGIN_BINDING,
    CONTEXT_PLUGIN_CONFIGURATION,
    CONTEXT_PLUGIN_DISABLEMENT,
    CONTEXT_RESOURCE_GRANT,
    CONTEXT_SECRET_BINDING,
    CONTEXT_SECRET_DISABLEMENT,
    CONTEXT_SETTINGS,
    CONTEXT_WORKSPACE_GRANTS,
)
from perdura.kernel.context.partitions.delivery import (
    CONTEXT_DELIVERY,
    CONTEXT_DELIVERY_CIRCUIT,
)
from perdura.kernel.context.partitions.inbox import (
    CONTEXT_INBOX_ENTRY,
    CONTEXT_INBOX_SETTLED,
)
from perdura.kernel.context.partitions.inference import (
    CONTEXT_INFERENCE_ADMISSION,
    CONTEXT_INFERENCE_NOTE,
    CONTEXT_INFERENCE_TURN,
)
from perdura.kernel.context.partitions.legacy_execution import (
    CONTEXT_CONVERSATION,
    CONTEXT_CURRENT_STEP,
    CONTEXT_GOAL_RESULT_PUBLICATION,
    CONTEXT_GOAL_RESULT_VERSION,
    CONTEXT_MAINTAINED_HISTORY,
    CONTEXT_PROMPT_DEFINITION,
    CONTEXT_RUN,
    CONTEXT_RUN_NAME,
    CONTEXT_STEP,
    CONTEXT_STEP_PROMPT,
)
from perdura.kernel.context.partitions.message import CONTEXT_COMMUNICATION_MESSAGE
from perdura.kernel.context.partitions.metadata import (
    CONTEXT_CODE_GOAL_REVISION,
    CONTEXT_METADATA,
    CONTEXT_RECLAIM_ARCHIVE,
)
from perdura.kernel.context.partitions.namespace import (
    CONTEXT_NAMESPACE_HEAD,
    CONTEXT_NAMESPACE_VIEW,
)
from perdura.kernel.context.partitions.operation import CONTEXT_CURRENT_OPERATION
from perdura.kernel.context.partitions.operation_history import CONTEXT_OPERATION
from perdura.kernel.context.partitions.resource import (
    CONTEXT_GROUNDED_WRITE_VERSION,
    CONTEXT_REFERENCE,
    CONTEXT_RESOURCE,
    CONTEXT_RESOURCE_EXPORT,
)
from perdura.kernel.context.partitions.section import (
    CONTEXT_SECTION_ENTRY,
    CONTEXT_SECTIONS_HEAD,
)
from perdura.kernel.context.partitions.subscription import (
    CONTEXT_EVENT_SUBSCRIPTION,
    CONTEXT_PENDING_EVENT_FIRING,
    CONTEXT_SCHEDULE,
)
from perdura.kernel.context.partitions.value import CONTEXT_VALUE
from perdura.kernel.context.partitions.work import (
    CONTEXT_DELEGATION,
    CONTEXT_RESULT_PUBLICATION,
    CONTEXT_RESULT_VERSION,
    CONTEXT_WORK_ITEM,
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
)
from perdura.kernel.context.value_index import ValueIndex
from perdura.kernel.context.work.publications import ResultStore, restored_results
from perdura.kernel.context.work.records import WorkState
from perdura.kernel.delivery.models import DeliveryState
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.inbox.models import InboxState
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateCommitPlan,
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStateStoredRecord,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStatePartitionContract
from perdura.kernel.messaging.actor_state_partitions import (
    CONTEXT_STATE_PARTITIONS,
    ActorStatePartition,
    accepts_partition_catalog,
)
from perdura.kernel.messaging.actor_state_planning import (
    KeptRecord,
    carry_projected_partition_keys,
    initial_partition_delta,
    plan_projected_partition_deltas,
    prepare_projected_partition_keys,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.kernel.run.configuration_parts import (
    restored_configurations,
)
from perdura.kernel.run.configuration_storage import StoredRun
from perdura.kernel.run.maintenance_round import MaintainedContextHistory
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunNameEntry, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.step_storage import StoredStepProjection
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    RunId,
    StepId,
)
from pydantic import BaseModel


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
    for key in CONTEXT_RUN_CONFIGURATION.record_keys(materialization):
        (digest,) = CONTEXT_RUN_CONFIGURATION.key_parts(key)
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
                for key in CONTEXT_RUN_CONFIGURATION_PART.record_keys(materialization)
            ),
        ),
        held,
    )


def prepare_context_state_keys(state: ContextState) -> None:
    prepare_projected_partition_keys(CONTEXT_PARTITION_PROJECTIONS, state)


def carry_context_state_keys(previous: ContextState, resulting: ContextState) -> None:
    """Keep the writer's key indexes across a Message read by id.

    Holding one more Message, or knowing one absent, changes only the Message
    partition, which is planned without keys.
    """
    carry_projected_partition_keys(previous, resulting)


def plan_initial_context_state(state: ContextState) -> ActorStateInitialPlan:
    if state.log_position != 0:
        raise ValueError("Initial Context state must precede its first Message")
    deltas = tuple(
        initial_partition_delta(
            partition=projection.partition, values=projection.read_values(state)
        )
        for projection in CONTEXT_PARTITION_PROJECTIONS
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
    CONTEXT_OPERATION.partition,
    CONTEXT_VALUE.partition,
)

# Kinds of the legacy execution partition only a read of history needs: the
# Step history and its prompts. A Context opens with the rest of it.
CONTEXT_HISTORY_LEGACY_KINDS: frozenset[str] = frozenset(
    str(contract.kind)
    for contract in (CONTEXT_PROMPT_DEFINITION, CONTEXT_STEP, CONTEXT_STEP_PROMPT)
)

# The kinds of each partition a Context opens without: history only a read
# of history needs.
CONTEXT_HISTORY_KINDS: dict[ActorStatePartition, frozenset[str]] = {
    CONTEXT_RUN.partition: CONTEXT_HISTORY_LEGACY_KINDS,
    CONTEXT_INBOX_SETTLED.partition: frozenset((str(CONTEXT_INBOX_SETTLED.kind),)),
    CONTEXT_CODE_RUN_ARCHIVE.partition: frozenset(
        (str(CONTEXT_CODE_RUN_ARCHIVE.kind),)
    ),
}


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
    inbox: InboxState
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
    stored_goal_revision = CONTEXT_CODE_GOAL_REVISION.holds_records(materialization)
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
                if stored_goal_revision
                else CodeGoalRevision(value=materialization.context_goal_revision)
            ),
            uses_stored_goal_revision=stored_goal_revision,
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
        "inbox": _inbox(materialization),
        "results": restored_results(
            (
                *CONTEXT_RESULT_VERSION.payloads(materialization),
                *CONTEXT_GOAL_RESULT_VERSION.payloads(materialization),
            ),
            (
                *CONTEXT_RESULT_PUBLICATION.payloads(materialization),
                *CONTEXT_GOAL_RESULT_PUBLICATION.payloads(materialization),
            ),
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


def _inbox(materialization: ActorCurrentStateMaterialization) -> InboxState:
    """The live entries; the settled ones too when the read included them."""

    entries = CONTEXT_INBOX_ENTRY.payloads(materialization)
    if any(
        partial.partition is CONTEXT_INBOX_SETTLED.partition
        for partial in materialization.partial_partitions
    ):
        return InboxState(
            entries=entries,
            history_loaded=False,
            settled_keys=frozenset(
                (
                    MessageId(message_id),
                    ContextId(source_context_id),
                    MessageId(source_message_id),
                    parse_message_name(name),
                )
                for key in CONTEXT_INBOX_SETTLED.record_keys(materialization)
                for message_id, source_context_id, source_message_id, name in (
                    CONTEXT_INBOX_SETTLED.key_parts(key),
                )
            ),
        )
    return InboxState(
        entries=entries, settled=CONTEXT_INBOX_SETTLED.payloads(materialization)
    )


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
    root = materialization.root
    origins = materialization.message_posting_steps
    return held_view(
        communication,
        {
            record.ordinal: message
            for record, message in zip(records, communication.messages, strict=True)
        },
        count=next(
            descriptor.record_count
            for descriptor in (() if root is None else root.partitions)
            if descriptor.partition is partition
        ),
        counted=counted_messages(
            next(iter(CONTEXT_NAMESPACE_VIEW.payloads(materialization)), None)
        ),
        posting_steps=None
        if origins is None
        else frozenset((ContextId(context), StepId(step)) for context, step in origins),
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
            contract.decode_record(record)
            for record in records_of(contract.partition)
            if contract.owns_key(record.record_key)
        )

    return MessagePinSources(
        inbox_entries=decoded(CONTEXT_INBOX_ENTRY),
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
    value_index = ValueIndex(entries=CONTEXT_VALUE.payloads(materialization))
    registered_bodies = value_index.result_body_digests()
    operations = CONTEXT_OPERATION.payloads(materialization)
    if any(
        operation.value_ref is not None
        and operation.value_ref.blob.sha256 not in registered_bodies
        for operation in operations
    ):
        raise ValueError("Persisted syscall result has no Context history Resource pin")
    state = ContextState(
        **_current_fields(materialization),
        steps=_hydrate_steps(CONTEXT_STEP.payloads(materialization)),
        operations=NativeOperationState(operations=operations),
        value_index=value_index,
        step_prompts=StepPromptState(
            records=CONTEXT_STEP_PROMPT.payloads(materialization)
        ),
        prompt_definitions=PromptDefinitionState(
            records=CONTEXT_PROMPT_DEFINITION.payloads(materialization)
        ),
        archived_code_runs=CONTEXT_CODE_RUN_ARCHIVE.payloads(materialization),
    )
    if state.current_steps != CONTEXT_CURRENT_STEP.payloads(
        materialization
    ) or state.current_operations.operations != CONTEXT_CURRENT_OPERATION.payloads(
        materialization
    ):
        raise ValueError("Stored current Steps or Operations differ from history")
    return state
