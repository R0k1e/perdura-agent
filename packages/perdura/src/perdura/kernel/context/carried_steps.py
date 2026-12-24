"""Bring the work an Agent did in Steps into its context sections, once.

An Agent whose earlier work ran in Steps has that work only in its Step
records, which no inference reads. Before its first inference one Command
reads them here and writes what the Agent did since its last Maintenance into
the tail, as a CodeRun would have left it, and an earlier compressed summary
into the work history. The snapshot records how far it read, so nothing is
written twice and nothing reads the Steps for a prompt again.

Entries are only added, each at its own time. An Agent that already worked
natively keeps what it wrote or edited there, in its own order.
"""

from __future__ import annotations

import json

from perdura.abi.execution.agent_failure import agent_error_text
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.message import Message, MessageMeta, RuntimeMessageSource
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_sections import (
    ENTRY_SOURCE_LIMIT,
    ENTRY_TEXT_CHARS,
    ContextEntry,
    ContextSections,
    context_entry_id,
)
from perdura.kernel.context.context_tail import (
    CODE_KIND,
    SETTLEMENT_KIND,
    fact_entry_id,
    seeded_sections,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.step_decision import (
    MODEL_INFER_SYSCALL,
    AgentCompletionParsePolicy,
    ParsedAgentCompletion,
    StepCompletionRefused,
    parse_agent_completion,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.steps import StepProjection
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.run.maintenance_round import normal_steps_since_maintenance
from perdura.kernel.syscall.interrupted_operation_recovery import (
    RUNTIME_INTERRUPTED_BEFORE_EXECUTION,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

CARRY_STEPS = CommandName("context.steps.carry")
STEPS_CARRIED = parse_message_name("context.steps_carried")
_INTERRUPTED = (
    "It stopped while its code ran: whether the rest ran or took effect is "
    "unknown, and it is not run again."
)
_OUTCOMES = {
    StepTerminalKind.COMPLETED: "succeeded",
    StepTerminalKind.CANCELLED: "cancelled",
}


class StepsCarried(BaseModel):
    """The Steps before ``through`` are in the context sections."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    through: int = Field(ge=1)


class CarrySteps(BaseModel):
    """Bring every Step this Context holds into its context sections."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    through: int = Field(ge=1)
    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource


def steps_to_carry(state: ContextState) -> int | None:
    """How many Steps the sections must come to hold, None when they do."""

    through = int(legacy_steps.next_step_seq(state))
    return through if state.context_sections.head.carried_steps < through else None


def _submitted_code(
    state: ContextState, step: StepProjection
) -> ParsedAgentCompletion | None:
    """The code a Step ran, or was given before it was cut off."""

    execution = step.execution
    if execution is not None:
        return ParsedAgentCompletion(
            summary=execution.intent_summary, canonical_code=execution.canonical_code
        )
    decision = state.operations.decision_of(step.step_id)
    if decision is None or decision.outcome is not OperationOutcome.SUCCEEDED:
        return None
    try:
        return parse_agent_completion(
            ModelCompletion.model_validate(decision.succeeded_result.value),
            policy=AgentCompletionParsePolicy.NORMAL,
        )
    except StepCompletionRefused:
        return None


def _operation_line(operation: OperationRecord) -> str:
    if operation.phase is OperationPhase.REQUEST_COMMITTED or (
        operation.error is not None
        and operation.error.code == RUNTIME_INTERRUPTED_BEFORE_EXECUTION
    ):
        outcome = "not started"
    elif operation.outcome is not None:
        outcome = operation.outcome.value
    else:
        outcome = OperationOutcome.OUTCOME_UNKNOWN.value
    name = operation.request.tool_name or operation.request.name
    return f"operation {name}: {outcome}"


def _operation_lines(state: ContextState, step: StepProjection) -> tuple[str, ...]:
    """What each call of the Step's code came to, the Runtime's own left out.

    One call may be several operations; they say the same thing once.
    """

    lines: dict[tuple[str, str], str] = {}
    for operation in state.operations.originated_by_step(step.step_id):
        request = operation.request
        if request.name == MODEL_INFER_SYSCALL or (
            request.tool_name is None
            and operation.outcome is OperationOutcome.SUCCEEDED
        ):
            continue
        line = _operation_line(operation)
        call = request.invocation_key or str(operation.operation_id)
        lines.setdefault((call, line), line)
    return tuple(lines.values())


def _outcome_text(state: ContextState, step: StepProjection) -> str:
    terminal = step.terminal
    if terminal is None:
        raise ValueError("Only an ended Step leaves an outcome")
    execution = step.execution
    error = terminal.error
    lines: list[str] = []
    if terminal.interruption is not None:
        lines.append(f"Step {int(step.seq)} interrupted")
        lines.append(
            "None of its code ran."
            if terminal.interrupted_before_code
            else _INTERRUPTED
        )
    else:
        ended = _OUTCOMES.get(terminal.kind, "failed")
        if error is not None and error.return_not_taken:
            ended = _OUTCOMES[StepTerminalKind.COMPLETED]
        lines.append(f"Step {int(step.seq)} {ended}")
    output = terminal.output or terminal.execution_result
    if output is not None and output.value_excerpt is not None:
        lines.append(f"value: {output.value_excerpt}")
    if execution is not None and execution.text_output.display:
        lines.append(f"stdout:\n{execution.text_output.display}")
    if error is not None and terminal.interruption is None:
        stated = agent_error_text(error, stated_by_row=False)
        if stated:
            lines.append(stated)
    lines.extend(_operation_lines(state, step))
    return "\n".join(lines)


def _step_entries(
    state: ContextState, step: StepProjection
) -> tuple[tuple[OccurredAt, ContextEntry], ...]:
    """The code of one Step and how it ended, each at its time."""

    terminal = step.terminal
    if terminal is None or step.terminal_at is None:
        return ()
    code = _submitted_code(state, step)
    if code is None and terminal.interruption is not None:
        # It was cut off before the model answered: there is nothing to know.
        return ()
    source = (str(step.step_id),)
    ended = ContextEntry(
        id=fact_entry_id(SETTLEMENT_KIND, str(step.step_id)),
        kind=SETTLEMENT_KIND,
        text=_outcome_text(state, step)[:ENTRY_TEXT_CHARS],
        sources=source,
    )
    if code is None:
        return ((step.terminal_at, ended),)
    head = f"Step {int(step.seq)}"
    if code.summary is not None:
        head += f" {json.dumps(code.summary, ensure_ascii=False)}"
    submitted = ContextEntry(
        id=fact_entry_id(CODE_KIND, str(step.step_id)),
        kind=CODE_KIND,
        text=f"{head}\n{code.canonical_code}"[:ENTRY_TEXT_CHARS],
        sources=source,
    )
    return ((step.started_at, submitted), (step.terminal_at, ended))


def _entry_times(
    state: ContextState, tail: tuple[ContextEntry, ...]
) -> dict[str, OccurredAt]:
    """When each fact the tail shows was recorded, by its entry id.

    An entry with one source may name a Message; only those are
    looked up, by identity, so carrying reads none of the other Messages.
    """

    times: dict[str, OccurredAt] = {}
    for entry in tail:
        if len(entry.sources) != 1:
            continue
        posted = state.communication.find_message(MessageId(entry.sources[0]))
        if posted is not None:
            times[str(posted.message_id)] = posted.occurred_at
    for note in state.code_runs.notes:
        times[str(note.inference_id)] = note.at
    for record in state.code_runs.records:
        code_run_id = str(record.code_run_id)
        times[fact_entry_id(CODE_KIND, code_run_id)] = record.submitted_at
        if record.settled_at is not None:
            times[fact_entry_id(SETTLEMENT_KIND, code_run_id)] = record.settled_at
    return times


def _in_time_order(
    tail: tuple[ContextEntry, ...],
    carried: list[tuple[OccurredAt, ContextEntry]],
    times: dict[str, OccurredAt],
) -> tuple[ContextEntry, ...]:
    """The tail with each carried entry before the first later one.

    An entry the Agent wrote has no time of its own and stays where it is.
    """

    waiting = list(carried)
    merged: list[ContextEntry] = []
    for entry in tail:
        at = times.get(entry.id)
        if at is None and len(entry.sources) == 1:
            at = times.get(entry.sources[0])
        while at is not None and waiting and waiting[0][0] < at:
            merged.append(waiting.pop(0)[1])
        merged.append(entry)
    return (*merged, *(entry for _, entry in waiting))


def _with_summary(
    state: ContextState, history: tuple[ContextEntry, ...]
) -> tuple[ContextEntry, ...]:
    """The work history with the summary that replaced older Steps, if any."""

    compacted = legacy_steps.conversation_lineage(state).code_history
    through = compacted.compacted_until_step_index
    if through is None:
        return history
    covered = [
        step for step in legacy_steps.retained_steps(state) if step.seq <= through
    ]
    summary = ContextEntry(
        id=context_entry_id("seed", "steps", str(int(through))),
        kind="history",
        text=f"Steps 0 to {int(through)}, summarized:\n{compacted.compacted_text}"[
            :ENTRY_TEXT_CHARS
        ],
        sources=tuple(str(step.step_id) for step in covered[-ENTRY_SOURCE_LIMIT:]),
    )
    if any(entry.id == summary.id for entry in history):
        return history
    maintained = max(
        (
            step.seq
            for step in legacy_steps.retained_steps(state)
            if step.mode is StepMode.MAINTENANCE
        ),
        default=None,
    )
    if maintained is not None and maintained > through:
        return (summary, *history)
    return (*history, summary)


def carried_sections(state: ContextState, through: int) -> ContextSections:
    """The sections with the work of the Steps before ``through`` in them."""

    sections = seeded_sections(state)
    first = sections.head.carried_steps
    compacted = legacy_steps.conversation_lineage(
        state
    ).code_history.compacted_until_step_index
    carried = [
        timed
        for step in normal_steps_since_maintenance(state)
        if first <= int(step.seq) < through
        and (compacted is None or step.seq > compacted)
        for timed in _step_entries(state, step)
    ]
    unedited = sections.head.maintenance
    if unedited is not None and sections.staged_edits_of(unedited.run_id):
        raise ValueError("Steps are carried before a Maintenance edits the context")
    updated, version = sections.bumped()
    known = {entry.id for entry in sections.tail}
    tail = _in_time_order(
        sections.tail,
        [
            (at, entry.model_copy(update={"version": version}))
            for at, entry in sorted(carried, key=lambda item: item[0])
            if entry.id not in known
        ],
        _entry_times(state, sections.tail),
    )
    history = _with_summary(state, sections.history)
    head = updated.head.model_copy(update={"carried_steps": through})
    if head.maintenance is not None:
        # The Maintenance that starts with this inference maintains them too.
        staged = head.maintenance.model_copy(
            update={
                "frozen_version": version,
                "frozen_tail": tuple(entry.id for entry in tail),
                "history": history,
                "tail": tail,
            }
        )
        head = head.model_copy(update={"maintenance": staged})
    return updated.model_copy(update={"head": head, "history": history, "tail": tail})


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    if not isinstance(data, CarrySteps) or not isinstance(state, ContextState):
        raise ValueError("Carrying Steps requires Context state")
    if legacy_steps.has_active_step(state) or steps_to_carry(state) != data.through:
        raise ContextCommandRefused("These Steps are not the ones left to carry")
    return (
        Message(
            meta=MessageMeta(
                id=data.message_id,
                name=STEPS_CARRIED,
                at=data.occurred_at,
                source=data.source,
            ),
            data=StepsCarried(through=data.through),
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState) or not isinstance(
        message.data, StepsCarried
    ):
        raise ValueError("Carried Steps require Context state")
    return state.model_copy(
        update={"context_sections": carried_sections(state, message.data.through)}
    )


def carried_steps_command_definition() -> CommandDefinition:
    return CommandDefinition(
        name=CARRY_STEPS,
        actor_scope=ActorScope.CONTEXT,
        input_model=CarrySteps,
        fingerprint_projector=default_fingerprint_projector(CarrySteps),
        authorizer=lambda data, state: isinstance(data, CarrySteps)
        and isinstance(state, ContextState),
        decision=_decide,
        emitted_message_names=(STEPS_CARRIED,),
    )


def carried_steps_message_definition() -> MessageDefinition:
    return MessageDefinition(
        name=STEPS_CARRIED,
        scope=MessageScope.CONTEXT,
        payload=StepsCarried,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )


__all__ = [
    "CARRY_STEPS",
    "STEPS_CARRIED",
    "CarrySteps",
    "StepsCarried",
    "carried_steps_command_definition",
    "carried_steps_message_definition",
    "steps_to_carry",
]
