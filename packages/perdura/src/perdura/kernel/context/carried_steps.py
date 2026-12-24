"""Bring the work an Agent did in a released build into its context sections, once.

A released build ran an Agent's code in Steps; the upgrade keeps each as a
CodeRun with its archive, which no inference reads. Before its first
inference one Command reads them here and writes what the Agent did since its
last Maintenance into the tail, as a CodeRun would have left it, and an
earlier compressed summary into the work history. The snapshot records how
far it read, so nothing is written twice and nothing reads the archive for a
prompt again.

Entries are only added, each at its own time. An Agent that already worked
natively keeps what it wrote or edited there, in its own order.
"""

from __future__ import annotations

import json

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.message import Message, MessageMeta, RuntimeMessageSource
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunStatus,
)
from perdura.kernel.context.code_run_state import CodeRunOrigin, CodeRunRecord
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
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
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


def _archived_runs(
    state: ContextState,
) -> tuple[tuple[CodeRunRecord, ArchivedCodeRun], ...]:
    """Each CodeRun a released build ran as a Step, in order, with its archive.

    Only the state that holds the Context's history has them.
    """

    archive = {item.code_run_id: item for item in state.archived_code_runs}
    return tuple(
        (record, archive[str(record.code_run_id)])
        for record in state.code_runs.records
        if str(record.code_run_id) in archive
    )


def steps_to_carry(state: ContextState) -> int | None:
    """How many CodeRuns the sections must come to hold, None when they do."""

    archived = _archived_runs(state)
    if not archived:
        return None
    through = archived[-1][0].seq + 1
    return through if state.context_sections.head.carried_steps < through else None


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


def _operation_lines(state: ContextState, record: CodeRunRecord) -> tuple[str, ...]:
    """What each call of the code came to, the Runtime's own left out.

    One call may be several operations; they say the same thing once.
    """

    if record.claim_id is None:
        return ()
    lines: dict[tuple[str, str], str] = {}
    for operation in state.operations.of_code_run(record.claim_id):
        request = operation.request
        if (
            request.tool_name is None
            and operation.outcome is OperationOutcome.SUCCEEDED
        ):
            continue
        line = _operation_line(operation)
        call = request.invocation_key or str(operation.operation_id)
        lines.setdefault((call, line), line)
    return tuple(lines.values())


def _outcome_text(
    state: ContextState, record: CodeRunRecord, archived: ArchivedCodeRun
) -> str:
    lines: list[str] = []
    interrupted = archived.status is ArchivedCodeRunStatus.INTERRUPTED
    if interrupted:
        lines.append(f"Step {record.seq} interrupted")
        lines.append("None of its code ran." if archived.before_code else _INTERRUPTED)
    else:
        lines.append(f"Step {record.seq} {archived.status.value}")
    if archived.value is not None:
        lines.append(f"value: {archived.value}")
    if archived.stdout:
        lines.append(f"stdout:\n{archived.stdout}")
    if archived.error is not None and not interrupted:
        lines.append(archived.error.summary)
    lines.extend(_operation_lines(state, record))
    return "\n".join(lines)


def _step_entries(
    state: ContextState, record: CodeRunRecord, archived: ArchivedCodeRun
) -> tuple[tuple[OccurredAt, ContextEntry], ...]:
    """The code of one CodeRun and how it ended, each at its time."""

    code_run_id = str(record.code_run_id)
    if archived.code is None and archived.status is ArchivedCodeRunStatus.INTERRUPTED:
        # It was cut off before the model answered: there is nothing to know.
        return ()
    ended_at = record.settled_at or record.submitted_at
    source = (code_run_id,)
    ended = ContextEntry(
        id=fact_entry_id(SETTLEMENT_KIND, code_run_id),
        kind=SETTLEMENT_KIND,
        text=_outcome_text(state, record, archived)[:ENTRY_TEXT_CHARS],
        sources=source,
    )
    if archived.code is None:
        return ((ended_at, ended),)
    head = f"Step {record.seq}"
    if record.title is not None:
        head += f" {json.dumps(record.title, ensure_ascii=False)}"
    submitted = ContextEntry(
        id=fact_entry_id(CODE_KIND, code_run_id),
        kind=CODE_KIND,
        text=f"{head}\n{archived.code}"[:ENTRY_TEXT_CHARS],
        sources=source,
    )
    return ((record.submitted_at, submitted), (ended_at, ended))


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


def _summarized(
    archived: tuple[tuple[CodeRunRecord, ArchivedCodeRun], ...],
) -> tuple[int, ContextEntry] | None:
    """The summary that replaced the earlier CodeRuns, and the last it covers."""

    last = next(
        (
            index
            for index in range(len(archived) - 1, -1, -1)
            if archived[index][1].history_summary is not None
        ),
        None,
    )
    if last is None:
        return None
    record, item = archived[last]
    covered = [str(each.code_run_id) for each, _ in archived[: last + 1]]
    return record.seq, ContextEntry(
        id=context_entry_id("seed", "steps", str(record.seq)),
        kind="history",
        text=f"Steps 0 to {record.seq}, summarized:\n{item.history_summary}"[
            :ENTRY_TEXT_CHARS
        ],
        sources=tuple(covered[-ENTRY_SOURCE_LIMIT:]),
    )


def _with_summary(
    archived: tuple[tuple[CodeRunRecord, ArchivedCodeRun], ...],
    history: tuple[ContextEntry, ...],
) -> tuple[ContextEntry, ...]:
    """The work history with the summary that replaced older Steps, if any."""

    summarized = _summarized(archived)
    if summarized is None:
        return history
    through, summary = summarized
    if any(entry.id == summary.id for entry in history):
        return history
    maintained = _last_maintenance(archived)
    if maintained is not None and maintained > through:
        return (summary, *history)
    return (*history, summary)


def _last_maintenance(
    archived: tuple[tuple[CodeRunRecord, ArchivedCodeRun], ...],
) -> int | None:
    return max(
        (
            record.seq
            for record, _ in archived
            if record.origin is CodeRunOrigin.MAINTENANCE
        ),
        default=None,
    )


def carried_sections(state: ContextState, through: int) -> ContextSections:
    """The sections with the work of the CodeRuns before ``through`` in them."""

    archived = _archived_runs(state)
    sections = seeded_sections(state)
    first = sections.head.carried_steps
    summarized = _summarized(archived)
    compacted = None if summarized is None else summarized[0]
    maintained = _last_maintenance(archived)
    carried = [
        timed
        for record, item in archived
        if record.origin is CodeRunOrigin.INFERENCE
        and first <= record.seq < through
        and (maintained is None or record.seq > maintained)
        and (compacted is None or record.seq > compacted)
        for timed in _step_entries(state, record, item)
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
    history = _with_summary(archived, sections.history)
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
    if steps_to_carry(state) != data.through:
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
