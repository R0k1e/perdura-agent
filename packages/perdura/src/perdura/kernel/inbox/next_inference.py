"""Which Inference a Context starts next, decided on its rows at one position.

A Context runs one Inference at a time. When none runs, the next one answers a
control of a person, a waking event, the opening or a message, and reads every
other input that waits beside it. The caller holds admission, so nothing else
starts between this answer and the Command it becomes.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.channel_rows import endpoint_row, message_row
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    InferenceAdmission,
    InferenceNote,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import WORK_IDLE_REMINDED, WorkIdleReminded
from perdura.kernel.context.flag_rows import refusing_damage
from perdura.kernel.context.idle_rows import (
    awaits_nothing,
    control_waits,
    has_not_begun,
)
from perdura.kernel.context.maintenance_rows import work_waits, work_waits_for
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.rows import (
    INFERENCE,
    INPUT,
    MESSAGE,
    NOTE,
    WORK_ITEM,
    active_inference,
    context_of,
    last_ended_turn,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.wake_rows import entry_wakes
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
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
    # A message of someone else waits, also one that wakes nobody.
    said: bool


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
    if not waiting.said and (control := _control(rows)) is not None:
        return control
    if waiting.waking is not None and not (
        # A pending message leads the events beside it. Work that goes on after
        # an Inference ran full keeps an Inference of its own, and goes first.
        waiting.said and not any(map(_goes_on, waiting.events))
    ):
        return _events(waiting, waiting.waking)
    if (
        waiting.waking is None
        and has_not_begun(rows)
        and not (waiting.said and context_of(rows).layer is AgentRole.WORKSPACE)
    ):
        return _opening(rows)
    if waiting.messages:
        return _message(rows, waiting)
    return None if waiting.waking is None else _events(waiting, waiting.waking)


def forgotten_work(
    rows: RowReader, definitions: EffectiveMessageDefinitionRegistry
) -> tuple[WorkIdleReminded, OccurredAt] | None:
    """The open WorkItems an Agent went idle with, to remind it of them once.

    Idle means its last Inference ended, no code runs or waits, and nothing
    starts another one. Maintenance between them changes nothing. The time is
    when that Inference ended. An item that waits for something is not
    forgotten. The Inference that a reminder starts is never followed by
    another reminder.
    """

    last = last_ended_turn(rows)
    if (
        last is None
        or last.lifecycle is None
        or last.lifecycle.settled_at is None
        or not may_start_inference(rows)
        or has_open_code(rows)
        or work_waits(rows)
        or _waiting(rows, definitions).said
    ):
        return None
    if _was_reminded(rows, last):
        return None
    forgotten = tuple(
        item.work_item_id
        for item in rows.where(WORK_ITEM, *WORK_ITEM.unfinished)
        if item.waiting_for is None
    )
    if not forgotten:
        return None
    reminder = WorkIdleReminded(
        context_id=context_of(rows).context_id,
        after_inference_id=last.origin.operation_id,
        open_work_item_ids=forgotten,
    )
    return reminder, last.lifecycle.settled_at


def stopped_agent(
    rows: RowReader, definitions: EffectiveMessageDefinitionRegistry
) -> StoppedAgent | None:
    """Whether an Agent did all it will do by itself about its open work.

    It was reminded, the Inference of that reminder ended, nothing asks for
    another one, and nothing it started can still bring it anything. A new
    input ends the stop, and the next one is another.
    """

    last = last_ended_turn(rows)
    if (
        last is None
        or last.lifecycle is None
        or last.lifecycle.settled_at is None
        or not _was_reminded(rows, last)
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


def _was_reminded(rows: RowReader, turn: InferenceAdmission) -> bool:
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
    own = context_endpoint_id(context_of(rows).context_id)
    messages: list[InboxEntry] = []
    events: list[InboxEntry] = []
    waking: InboxEntry | None = None
    said = False
    for entry in sound_inputs(rows, "unclaimed"):
        if entry.channel_id is None:
            if refusing_damage(rows, entry) is None and not work_waits_for(rows, entry):
                events.append(entry)
                if waking is None and entry_wakes(rows, entry, definitions):
                    waking = entry
            continue
        posted = message_row(rows, entry.source_message_id)
        if posted.sender_endpoint_id == own or refusing_damage(rows, entry) is not None:
            continue
        said = True
        if not _answers_a_finished_call(rows, posted) and entry_wakes(
            rows, entry, definitions
        ):
            messages.append(entry)
    return _Waiting(
        messages=tuple(messages), events=tuple(events), waking=waking, said=said
    )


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


def _opening(rows: RowReader) -> NextInference:
    context = context_of(rows)
    if context.responsible_endpoint_id is None:
        raise ContextCommandRefused("Creation requires a responsible endpoint")
    return NextInference(
        message=None,
        wake=context.creation_message_id or context.opened_message_id,
        occurred_at=endpoint_row(rows, context.responsible_endpoint_id).registered_at,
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


def _answers_a_finished_call(
    rows: RowReader, posted: PostedCommunicationMessage
) -> bool:
    """Whether a reply decides only an approval that a released Run waited for."""

    if (
        not isinstance(posted.content, InteractionResponseContent)
        or posted.reply_to is None
    ):
        return False
    card = rows.get(MESSAGE, str(posted.reply_to))
    return (
        card is not None
        and isinstance(card.content, InteractionRequestContent)
        and isinstance(card.content.request, ApprovalRequest)
        and card.content.request.waits_for_decision
        and card.content.run_id is not None
        and any(
            ran.lifecycle is not None
            and ran.lifecycle.phase is InferencePhase.SUCCEEDED
            for ran in rows.sound_where(
                INFERENCE, "legacy_run", str(card.content.run_id)
            )
        )
    )


__all__ = [
    "NextInference",
    "forgotten_work",
    "input_wakes_agent",
    "may_start_inference",
    "next_inference",
    "responsible_endpoint",
]
