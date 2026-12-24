"""Records of the retired Run and Step execution, kept readable."""

from __future__ import annotations

from perdura.kernel.context.conversation_lineage import ConversationLineage
from perdura.kernel.context.partitions.results import (
    publication_key,
    publication_segment,
    version_key,
    version_segment,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import (
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionRecord
from perdura.kernel.execution.step_prompt_record import StepPromptRecord
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection
from perdura.kernel.run.configuration_storage import StoredRun
from perdura.kernel.run.maintenance_round import MaintainedContextHistory
from perdura.kernel.run.models import RunNameEntry
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.step_storage import StoredStepProjection

CONTEXT_RUN = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    StoredRun,
    lambda item: actor_state_record_key(str(item.invocation.run_id)),
    kind="run",
    retired="context.execution",
)

CONTEXT_STEP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    StoredStepProjection,
    lambda item: actor_state_record_key(str(item.step_id)),
    kind="step",
    retired="context.step",
)

# The current Steps, each whole, so a Context opens without its Step history.
CONTEXT_CURRENT_STEP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    StepProjection,
    lambda item: actor_state_record_key(str(item.step_id)),
    kind="current_step",
    retired="context.current_step",
)

CONTEXT_STEP_PROMPT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    StepPromptRecord,
    lambda item: actor_state_record_key(str(item.step_id)),
    kind="step_prompt",
    retired="context.step_prompt",
)

CONTEXT_PROMPT_DEFINITION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    PromptDefinitionRecord,
    lambda item: actor_state_record_key(item.digest),
    kind="prompt_definition",
    retired="context.prompt_definition",
)

# The name people see for each named Run, kept out of the Run record.
CONTEXT_RUN_NAME = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    RunNameEntry,
    lambda item: actor_state_record_key(str(item.run_id)),
    kind="run_name",
    retired="context.run_name",
)

# At most one record: the conversation lineage every Run of the Context extends.
CONTEXT_CONVERSATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    ConversationLineage,
    lambda _item: actor_state_record_key("lineage"),
    kind="conversation",
    retired="context.conversation",
)

CONTEXT_MAINTAINED_HISTORY = singleton_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    MaintainedContextHistory,
    kind="maintained_history",
    retired="context.maintained_history",
)

# The goal results of Runs, recorded before results belonged to a WorkItem.
CONTEXT_GOAL_RESULT_VERSION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    StoredResultVersion,
    version_key,
    kind="goal_result_version",
    retired="context.goal_result_version",
)

CONTEXT_GOAL_RESULT_PUBLICATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
    StoredResultPublication,
    publication_key,
    kind="goal_result_publication",
    retired="context.goal_result_publication",
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
        _KINDS := (
            CONTEXT_RUN,
            CONTEXT_STEP,
            CONTEXT_CURRENT_STEP,
            CONTEXT_STEP_PROMPT,
            CONTEXT_PROMPT_DEFINITION,
            CONTEXT_RUN_NAME,
            CONTEXT_CONVERSATION,
            CONTEXT_MAINTAINED_HISTORY,
            CONTEXT_GOAL_RESULT_VERSION,
            CONTEXT_GOAL_RESULT_PUBLICATION,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RUN.partition,
        read_segments=lambda state: (
            CONTEXT_RUN.derived_segment(
                (),
                state.runs,
                StoredRun.from_run,
                key_of=lambda run: actor_state_record_key(run.invocation.run_id),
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
        partition=CONTEXT_RUN_NAME.partition,
        read_segments=lambda state: (CONTEXT_RUN_NAME.segment(state.run_names),),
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
        partition=CONTEXT_MAINTAINED_HISTORY.partition,
        read_segments=lambda state: (
            CONTEXT_MAINTAINED_HISTORY.segment(
                () if state.maintained_history is None else (state.maintained_history,)
            ),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_GOAL_RESULT_VERSION.partition,
        read_segments=lambda state: (
            version_segment(CONTEXT_GOAL_RESULT_VERSION, state, with_work_item=False),
            publication_segment(
                CONTEXT_GOAL_RESULT_PUBLICATION, state, with_work_item=False
            ),
        ),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)


def legacy_kinds_except(*kept: str | None) -> frozenset[str]:
    """Every kind of the legacy partition but these, for a read that skips them."""

    return frozenset(
        str(contract.kind) for contract in _KINDS if contract.kind not in kept
    )
