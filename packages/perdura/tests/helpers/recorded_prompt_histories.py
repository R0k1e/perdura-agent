"""Native Run prompt histories with changed fronts and summaries."""

from __future__ import annotations

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentPromptWindowPolicy,
    SectionPlacement,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryRecord
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import render_agent_prompt
from perdura.kernel.execution.agent_prompt_segments import RetainedDefinitionSegment
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.step_prompt_record import (
    definition_segment_digest,
    recorded_definition_segment,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.run.models import RunRecord
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED, SyscallRequested
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    OccurredAt,
    RunId,
    SchemaVersion,
    StepId,
    StepSeq,
)

from helpers.long_context_history import LongContext

SECOND_STATIC_PROMPT = '{"base_instructions":["Be exact.","Name what changed."]}'


def capture_definition(
    *,
    context: AgentContext,
    run: RunRecord,
    namespace: AgentDataPlaneNamespaceObservation,
    run_started_at: OccurredAt,
) -> RetainedDefinitionSegment:
    """Capture the actual rendered front for a synthetic current history."""
    snapshot = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=False
        ),
        namespace=namespace,
        run_started_at=run_started_at,
    )
    return recorded_definition_segment(snapshot)


def run_request_records(
    context: LongContext,
    run_id: RunId,
) -> tuple[MessageHistoryRecord, ...]:
    """The Run's `syscall.requested` Messages as a log reader returns them."""

    records: list[MessageHistoryRecord] = []
    for position, message in enumerate(context.log.values(), start=1):
        if message.meta.name != SYSCALL_REQUESTED:
            continue
        payload = message.data
        assert isinstance(payload, SyscallRequested)
        if payload.run_id != run_id:
            continue
        records.append(
            MessageHistoryRecord(
                scope=MessageScope.CONTEXT,
                owner_id=str(context.state.record.context_id),
                position=LogPosition(position),
                command_id=CommandId(f"command-{position}"),
                command_name=CommandName("record_syscall_request"),
                command_fingerprint="0" * 64,
                batch_index=0,
                batch_size=1,
                message_id=message.meta.id,
                message_name=str(message.meta.name),
                source=message.meta.source,
                occurred_at=message.meta.at,
                reply_to=message.meta.reply_to,
                caused_by=message.meta.caused_by,
                schema_version=SchemaVersion(1),
                data=payload.model_dump(mode="json"),
            )
        )
    return tuple(records)


def with_second_front(
    state: ContextState,
    run_id: RunId,
    *,
    from_index: int,
    static_prompt_content: str = SECOND_STATIC_PROMPT,
) -> tuple[ContextState, str]:
    """The Run's Steps from `from_index` on name a second front; its digest."""

    second = RetainedDefinitionSegment(
        static_prompt_content=static_prompt_content,
        sections=(
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Run",
                body=f'{{"description":"Continue {run_id}"}}',
                placement=SectionPlacement.DEFINITION,
            ),
        ),
    )
    digest = definition_segment_digest(second)
    assert digest is not None
    jumped = {step.step_id for step in state.steps_of(run_id)[from_index:]}
    return (
        state.model_copy(
            update={
                "step_prompts": StepPromptState(
                    records=tuple(
                        record.model_copy(update={"definition_digest": digest})
                        if record.step_id in jumped
                        else record
                        for record in state.step_prompts.records
                    )
                ),
                "prompt_definitions": state.prompt_definitions.recorded_if_absent(
                    digest, second
                ),
            }
        ),
        digest,
    )


def summarized_through(
    state: ContextState,
    run_id: RunId,
    *,
    step_index: int,
) -> ContextState:
    """A retained-turns compaction replaced the conversation's prefix.

    `step_index` is a Step number within `run_id`, so the cursor is the
    number that Step has in the conversation.
    """
    history = CodeHistoryState(
        compacted_text="The first Steps read the inputs.",
        compacted_until_step_index=state.steps_of(run_id)[step_index].seq,
        compacted_prefix_mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
    )
    return state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"code_history": history}
            )
        }
    )


def as_compression_step(state: ContextState, step_id: StepId) -> ContextState:
    """The recorded Step ran in compression mode."""
    return state.model_copy(
        update={
            "steps": tuple(
                step.model_copy(update={"mode": StepMode.COMPRESSION})
                if step.step_id == step_id
                else step
                for step in state.steps
            )
        }
    )


__all__ = [
    "SECOND_STATIC_PROMPT",
    "as_compression_step",
    "capture_definition",
    "run_request_records",
    "summarized_through",
    "with_second_front",
]
