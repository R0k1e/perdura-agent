"""Which Inference a Context starts next, decided on its rows at one position.

A Context runs one Inference at a time. When none runs, the next one answers a
control of a person, a waking event, the opening or a message, and reads every
other input that waits beside it. What arrives before its prompt is built is
decided the same way, and the Inference takes that too. The caller holds admission, so nothing else
starts between this answer and the Command it becomes.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.kernel.communication.channel_rows import endpoint_row, message_row
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
)
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    InferenceAdmission,
    InferenceNote,
    ReleasedRunState,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import WORK_IDLE_REMINDED, WorkIdleReminded
from perdura.kernel.context.flag_rows import refusing_damage
from perdura.kernel.context.idle_rows import (
    awaits_nothing,
    control_waits,
    has_not_begun,
)
from perdura.kernel.context.lost_inferences import has_answered, held_inputs
from perdura.kernel.context.maintenance_rows import work_waits, work_waits_for
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.rows import (
    INFERENCE,
    INPUT,
    NOTE,
    WORK_ITEM,
    active_inference,
    context_of,
    last_ended_turn,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.inbox.claims import goal_revision, sound_input
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.wake_rows import entry_wakes
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import MessageId, OccurredAt, OperationId


@dataclass(frozen=True, slots=True)
class NextInference:
    """What the next Inference answers, and which other inputs it reads."""

    # The message that leads it; without one, `wake` does.
    message: InboxEntry | None
    wake: MessageId | None
    occurred_at: OccurredAt
    claimed: tuple[MessageId, ...] = ()


@dataclass(frozen=True, slots=True)
class StoppedAgent:
    """An Agent that stopped with work open: its last Inference and last words."""

    after_inference_id: OperationId
    at: OccurredAt
    reply: InferenceNote | None
    # Set when its last Inference failed: it did not stop by its own choice.
    failure: RunFailure | None = None


@dataclass(frozen=True, slots=True)
class _Waiting:
    """The inputs nobody claimed, oldest first, by what may be done with them."""

    messages: tuple[InboxEntry, ...]
    events: tuple[InboxEntry, ...]
    # The first event that wakes the Agent. Any Inference reads all of them.
    waking: InboxEntry | None


def responsible_endpoint(rows: RowReader) -> ContextEndpointDescriptor:
    """The Agent that answers in this Context."""

    context = context_of(rows)
    endpoint_id = context.responsible_endpoint_id
    if endpoint_id is None:
        raise ContextCommandRefused("Context has no responsible endpoint")
    descriptor = endpoint_row(rows, endpoint_id).endpoint.descriptor
    if (
        not isinstance(descriptor, ContextEndpointDescriptor)
        or descriptor.context_id != context.context_id
    ):
        raise ContextCommandRefused("Context responsibility is not Context-owned")
    return descriptor


def may_start_inference(rows: RowReader) -> bool:
    """Whether a new Inference may start here if something asks for one."""

    context = context_of(rows)
    return (
        context.lifecycle is ContextLifecycle.OPEN
        and not context.paused
        and not (
            context.creation_requires_activation and context.creation_message_id is None
        )
        and active_inference(rows) is None
    )


def next_inference(
    rows: RowReader, definitions: EffectiveMessageDefinitionRegistry
) -> NextInference | None:
    """The Inference to admit now, or None while nothing asks for one."""

    if not may_start_inference(rows):
        return None
    waiting = _waiting(rows, definitions)
    if not waiting.messages and (control := _control(rows)) is not None:
        return control
    if waiting.waking is not None and (
        # A message leads the events beside it. Work that goes on after an
        # Inference ran full keeps an Inference of its own, and goes first.
        not waiting.messages or any(map(_goes_on, waiting.events))
    ):
        return _events(waiting, waiting.waking)
    if waiting.messages:
        return _message(rows, waiting)
    return _opening(rows, waiting) if has_not_begun(rows) else None


def inference_with_what_waits(
    rows: RowReader,
    definitions: EffectiveMessageDefinitionRegistry,
    inference_id: OperationId,
) -> NextInference | None:
    """This Inference as it is admitted again, or None while nothing asks for it.

    Its prompt shows what arrived after its admission, so it takes that, unless
    a model answered it already. The lead is the one `next_inference` chooses
    when all of it waits: a message leads an event or the opening. Work that
    goes on after an Inference ran full, or for a control, stays the lead. Only
    what it then takes asks for it, so it is never admitted twice for one input.
    """

    active = active_inference(rows)
    if (
        active is None
        or active.origin.operation_id != inference_id
        or active.maintenance
        or active.goal_revision != goal_revision(rows)
        or context_of(rows).paused
        or has_answered(rows, inference_id)
    ):
        return None
    claimed = RowPage(lookup=("claimed_by", str(inference_id)))
    if any(
        isinstance(entry, StoredRowInvalid)
        for _number, entry in rows.readable(INPUT, claimed)
    ):
        # A claim on a damaged row cannot be written again.
        return None
    lead = sound_input(rows, active.origin.input_message_id)
    waiting = _waiting(rows, definitions)
    messages = () if lead is not None and _goes_on(lead) else waiting.messages
    events = tuple(entry for entry in waiting.events if not _goes_on(entry))
    if not messages and not any(
        entry_wakes(rows, entry, definitions) for entry in events
    ):
        return None
    wake: MessageId | None = active.request_message_id
    goes_on = active.continued_from is not None
    answers = active.communication_origin is not None and not goes_on
    message = lead if answers else None
    at = active.admitted_at
    if messages and message is None and not goes_on:
        lead = message = messages[0]
        at = message_row(rows, message.source_message_id).occurred_at
    if message is not None and wake != context_of(rows).control_message_id:
        wake = None
    beside = (
        *held_inputs(rows, str(inference_id)),
        *messages,
        *events,
    )
    return NextInference(
        message=message,
        wake=wake,
        occurred_at=at,
        claimed=tuple(
            entry.message_id
            for entry in sorted(beside, key=lambda entry: int(entry.position))
            if lead is None or entry.message_id != lead.message_id
        ),
    )


def forgotten_work(
    rows: RowReader, definitions: EffectiveMessageDefinitionRegistry
) -> tuple[WorkIdleReminded, OccurredAt] | None:
    """The open WorkItems an Agent went idle with, to remind it of them once.

    Idle means its last Inference ended, no code runs or waits, and nothing
    starts another one. Maintenance between them changes nothing. The time is
    when that Inference ended. An item that waits for something is not
    forgotten, and neither are items it was reminded of before: an input that
    came since says nothing new of them. The Inference that a reminder starts
    is never followed by another reminder. Neither is a released Run that does
    not go on after the upgrade: released builds reminded nobody, and an
    upgrade by itself asks no model.
    """

    last = last_ended_turn(rows)
    if (
        last is None
        or last.lifecycle is None
        or last.lifecycle.settled_at is None
        or last.at_upgrade in {ReleasedRunState.ENDED, ReleasedRunState.STOPPED}
        or not may_start_inference(rows)
        or has_open_code(rows)
        or work_waits(rows)
        or _waiting(rows, definitions).messages
    ):
        return None
    forgotten = _at_rest(rows)
    if not forgotten or _was_reminded(rows, last, forgotten):
        return None
    reminder = WorkIdleReminded(
        context_id=context_of(rows).context_id,
        after_inference_id=last.origin.operation_id,
        open_work_item_ids=tuple(item.work_item_id for item in forgotten),
    )
    return reminder, last.lifecycle.settled_at


def stopped_agent(
    rows: RowReader, definitions: EffectiveMessageDefinitionRegistry
) -> StoppedAgent | None:
    """Whether an Agent did all it will do by itself about its open work.

    It was reminded, an Inference that knew of it ended, nothing asks for
    another one, and nothing it started can still bring it anything. A new
    input ends the stop, and the next one is another.
    """

    last = last_ended_turn(rows)
    if (
        last is None
        or last.lifecycle is None
        or last.lifecycle.settled_at is None
        or not _was_reminded(rows, last, _at_rest(rows))
        or not may_start_inference(rows)
        or not awaits_nothing(rows)
        or work_waits(rows)
        or next_inference(rows, definitions) is not None
    ):
        return None
    return StoppedAgent(
        after_inference_id=last.origin.operation_id,
        at=last.lifecycle.settled_at,
        reply=_last_reply(rows),
        failure=last.lifecycle.failure,
    )


def left_open(item: WorkItemRecord) -> bool:
    """Whether a stop of its owner leaves this WorkItem at rest.

    An item that waits for something its owner declared is not.
    """

    return not item.phase.is_terminal and item.waiting_for is None


def failure_leaving_open(
    rows: RowReader,
    item: WorkItemRecord,
    definitions: EffectiveMessageDefinitionRegistry,
) -> RunFailure | None:
    """The failure after which the owner of this open WorkItem does not go on."""

    stop = stopped_agent(rows, definitions) if left_open(item) else None
    return None if stop is None else stop.failure


def _at_rest(rows: RowReader) -> tuple[WorkItemRecord, ...]:
    return tuple(filter(left_open, rows.where(WORK_ITEM, *WORK_ITEM.unfinished)))


def _was_reminded(
    rows: RowReader, turn: InferenceAdmission, items: tuple[WorkItemRecord, ...]
) -> bool:
    """Whether the Agent knew at this turn that it leaves these items open."""

    if items and all(item.reminded for item in items):
        return True
    woken_by = rows.get(INPUT, str(turn.request_message_id))
    return woken_by is not None and woken_by.name == WORK_IDLE_REMINDED


def _last_reply(rows: RowReader) -> InferenceNote | None:
    """The newest closing text of an Inference that was no Maintenance."""

    for note in reversed(rows.all(NOTE)):
        said_by = rows.sound_row(INFERENCE, str(note.inference_id))
        if said_by is not None and not said_by.maintenance:
            return note
    return None


def _waiting(
    rows: RowReader, definitions: EffectiveMessageDefinitionRegistry
) -> _Waiting:
    messages: list[InboxEntry] = []
    events: list[InboxEntry] = []
    waking: InboxEntry | None = None
    for entry in sound_inputs(rows, "unclaimed"):
        if refusing_damage(rows, entry) is not None:
            continue
        if entry.channel_id is not None:
            messages.append(entry)
        elif not work_waits_for(rows, entry):
            events.append(entry)
            if waking is None and entry_wakes(rows, entry, definitions):
                waking = entry
    return _Waiting(messages=tuple(messages), events=tuple(events), waking=waking)


def input_wakes_agent(
    rows: RowReader,
    waiting: InboxEntry | StoredRowInvalid,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Whether an input nobody claimed wakes the Agent, or a notice of its loss."""

    return isinstance(waiting, StoredRowInvalid) or entry_wakes(
        rows, waiting, definitions
    )


def _goes_on(entry: InboxEntry) -> bool:
    """Whether an event hands on the work of an Inference that ran full."""

    return entry.name == INFERENCE_CONTEXT_FULL


def _control(rows: RowReader) -> NextInference | None:
    context = context_of(rows)
    if (
        not control_waits(rows)
        or context.control_message_id is None
        or context.control_occurred_at is None
    ):
        return None
    return NextInference(
        message=None,
        wake=context.control_message_id,
        occurred_at=context.control_occurred_at,
    )


def _events(waiting: _Waiting, lead: InboxEntry) -> NextInference:
    """One Inference reads every event that waits now.

    Such are the settlements of all the code that a Host stop ended.
    """

    return NextInference(
        message=None,
        wake=lead.message_id,
        occurred_at=lead.at,
        claimed=tuple(
            entry.message_id for entry in waiting.events if entry is not lead
        ),
    )


def _opening(rows: RowReader, waiting: _Waiting) -> NextInference:
    context = context_of(rows)
    if context.responsible_endpoint_id is None:
        raise ContextCommandRefused("Creation requires a responsible endpoint")
    return NextInference(
        message=None,
        wake=context.creation_message_id or context.opened_message_id,
        occurred_at=endpoint_row(rows, context.responsible_endpoint_id).registered_at,
        claimed=tuple(entry.message_id for entry in waiting.events),
    )


def _message(rows: RowReader, waiting: _Waiting) -> NextInference:
    """The oldest message leads, and claims every other input that waits.

    Then none of them wakes an Inference of its own afterwards.
    """

    lead, *others = waiting.messages
    context = context_of(rows)
    resumes = (
        context.control_action is ContextControlAction.RESUME
        and context.control_message_id is not None
        and not rows.keys(INFERENCE, "request", str(context.control_message_id))
    )
    beside = sorted(
        (*others, *(entry for entry in waiting.events if not _goes_on(entry))),
        key=lambda entry: int(entry.position),
    )
    return NextInference(
        message=lead,
        wake=context.control_message_id if resumes else None,
        occurred_at=message_row(rows, lead.source_message_id).occurred_at,
        claimed=tuple(entry.message_id for entry in beside),
    )


__all__ = [
    "NextInference",
    "forgotten_work",
    "inference_with_what_waits",
    "input_wakes_agent",
    "may_start_inference",
    "next_inference",
    "responsible_endpoint",
]
