"""Records of the retired Run and Step execution, kept readable."""

from __future__ import annotations

from perdura.kernel.context.conversation_lineage import ConversationLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionRecord
from perdura.kernel.execution.step_prompt_record import StepPromptRecord
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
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
    ActorStatePartition.CONTEXT_RUN,
    StoredRun,
    lambda item: actor_state_record_key(str(item.invocation.run_id)),
)

CONTEXT_STEP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_STEP,
    StoredStepProjection,
    lambda item: actor_state_record_key(str(item.step_id)),
)

# The current Steps, each whole, so a Context opens without its Step history.
CONTEXT_CURRENT_STEP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CURRENT_STEP,
    StepProjection,
    lambda item: actor_state_record_key(str(item.step_id)),
)

CONTEXT_STEP_PROMPT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_STEP_PROMPT,
    StepPromptRecord,
    lambda item: actor_state_record_key(str(item.step_id)),
)

CONTEXT_PROMPT_DEFINITION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PROMPT_DEFINITION,
    PromptDefinitionRecord,
    lambda item: actor_state_record_key(item.digest),
)

# The name people see for each named Run, kept out of the Run record.
CONTEXT_RUN_NAME = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN_NAME,
    RunNameEntry,
    lambda item: actor_state_record_key(str(item.run_id)),
)

# At most one record: the conversation lineage every Run of the Context extends.
CONTEXT_CONVERSATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CONVERSATION,
    ConversationLineage,
    lambda _item: actor_state_record_key("lineage"),
)

CONTEXT_MAINTAINED_HISTORY = singleton_partition_contract(
    ActorStatePartition.CONTEXT_MAINTAINED_HISTORY, MaintainedContextHistory
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_RUN,
    CONTEXT_STEP,
    CONTEXT_CURRENT_STEP,
    CONTEXT_STEP_PROMPT,
    CONTEXT_PROMPT_DEFINITION,
    CONTEXT_RUN_NAME,
    CONTEXT_CONVERSATION,
    CONTEXT_MAINTAINED_HISTORY,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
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
)
