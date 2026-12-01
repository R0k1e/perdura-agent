"""Canonical visible Work lifecycle facts folded into `job.changed` lines.

Each visible Work fact (`work.created`, `.started`, `.completed`,
`.cancelled`, `.wait.resolved`, `.wait.deadline_noticed`) carries no
presentation of its own any more: the Agent reads it only through the
`WorkChangeLine` this module mints for `job.changed`. `_payload` stays the one shared decoder
for these six payload types, since `_wake_reason` and `_wait_identity` both
read fields of the wait-outcome payloads themselves.
"""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.context.change import (
    ContextChangeLine,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_WAIT_DEADLINE_NOTICED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkWaitDeadlineNoticed,
    WorkWaitResolved,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import (
    WorkCancellationReason,
    WorkItemDefinition,
)
from perdura.kernel.context.work.state import WorkState
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.primitive.identities import ContextId, MessageId, WorkItemId
from pydantic import BaseModel

type WorkLifecyclePayload = (
    WorkCreated
    | WorkStarted
    | WorkCompleted
    | WorkCancelled
    | WorkWaitResolved
    | WorkWaitDeadlineNoticed
)

_VISIBLE_NAMES = frozenset(
    {
        WORK_CREATED,
        WORK_STARTED,
        WORK_COMPLETED,
        WORK_CANCELLED,
        WORK_WAIT_RESOLVED,
        WORK_WAIT_DEADLINE_NOTICED,
    }
)


def _payload(message: Message) -> WorkLifecyclePayload:
    """Decode one visible Work fact's own payload, by its exact Message name.

    Shared by the readers of a decoded payload -- `_wake_reason`
    (`WorkWaitResolved.wake_reason`) and `_wait_identity` (both wait-outcome
    payloads' own identities) -- and by `_referenced_work_item_id` below,
    through the same closed dispatch this whole module keeps for every visible
    Work fact.
    """

    model_type: type[BaseModel]
    if message.meta.name == WORK_CREATED:
        model_type = WorkCreated
    elif message.meta.name == WORK_STARTED:
        model_type = WorkStarted
    elif message.meta.name == WORK_COMPLETED:
        model_type = WorkCompleted
    elif message.meta.name == WORK_CANCELLED:
        model_type = WorkCancelled
    elif message.meta.name == WORK_WAIT_RESOLVED:
        model_type = WorkWaitResolved
    elif message.meta.name == WORK_WAIT_DEADLINE_NOTICED:
        model_type = WorkWaitDeadlineNoticed
    else:
        raise ValueError(
            "work.transform._payload: unregistered Message name; "
            f"name={message.meta.name!r}"
        )
    validated = require_closed_frozen_model_instance(
        message.data,
        model_type=model_type,
        location=f"work.transform.payload message_id={message.meta.id!r}",
    )
    if not isinstance(
        validated,
        WorkCreated
        | WorkStarted
        | WorkCompleted
        | WorkCancelled
        | WorkWaitResolved
        | WorkWaitDeadlineNoticed,
    ):
        raise ValueError("work.transform._payload: invalid payload model")
    return validated


def _referenced_work_item_id(message: Message) -> WorkItemId:
    """The WorkItem one already-created visible Work fact names."""

    name = message.meta.name
    model_type: type[BaseModel]
    if name == WORK_STARTED:
        model_type = WorkStarted
    elif name == WORK_COMPLETED:
        model_type = WorkCompleted
    elif name == WORK_CANCELLED:
        model_type = WorkCancelled
    elif name == WORK_WAIT_RESOLVED:
        model_type = WorkWaitResolved
    elif name == WORK_WAIT_DEADLINE_NOTICED:
        model_type = WorkWaitDeadlineNoticed
    else:
        raise ValueError(
            "work.transform: expected a visible Work lifecycle Message that "
            f"names an existing WorkItem; name={name!r}"
        )
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=model_type,
        location="work.transform.referenced_work_item",
    )
    if not isinstance(
        payload,
        WorkStarted
        | WorkCompleted
        | WorkCancelled
        | WorkWaitResolved
        | WorkWaitDeadlineNoticed,
    ):
        raise ValueError("work.transform._referenced_work_item_id: invalid payload")
    return payload.work_item_id


def _created_work_item(message: Message) -> WorkItemDefinition:
    created = require_closed_frozen_model_instance(
        message.data,
        model_type=WorkCreated,
        location="work.transform.created",
    )
    return created.work_item


def work_message_owner_context_id(state: WorkState, message: Message) -> ContextId:
    """The Task that owns the WorkItem one visible Work fact is about."""

    if message.meta.name == WORK_CREATED:
        return _created_work_item(message).context_id
    return state.require(_referenced_work_item_id(message)).context_id


_TRANSITION_BY_NAME = {
    WORK_CREATED: WorkChangeTransition.CREATED,
    WORK_STARTED: WorkChangeTransition.STARTED,
    WORK_COMPLETED: WorkChangeTransition.COMPLETED,
    WORK_CANCELLED: WorkChangeTransition.CANCELLED,
    WORK_WAIT_RESOLVED: WorkChangeTransition.WAIT_RESOLVED,
    WORK_WAIT_DEADLINE_NOTICED: WorkChangeTransition.WAIT_DEADLINE_NOTICED,
}


def _change_line(
    message: Message,
    state: WorkState,
    created_in_batch: dict[WorkItemId, WorkItemDefinition],
) -> WorkChangeLine:
    """One line for one visible Work fact.

    A batch may create a WorkItem and move it in the same commit -- a
    maintenance request does exactly that -- so an item created by this same
    batch is resolved from the fact that created it, which the pre-decision
    `WorkState` cannot yet know about.
    """

    if message.meta.name == WORK_CREATED:
        definition = _created_work_item(message)
        goal, owner_context_id = definition.goal, definition.context_id
    else:
        work_item_id = _referenced_work_item_id(message)
        in_batch = created_in_batch.get(work_item_id)
        if in_batch is not None:
            goal, owner_context_id = in_batch.goal, in_batch.context_id
        else:
            record = state.require(work_item_id)
            goal, owner_context_id = record.goal, record.context_id
    wait_identity = _wait_identity(message)
    return WorkChangeLine(
        transition=_TRANSITION_BY_NAME[message.meta.name],
        goal=goal,
        owner_context_id=owner_context_id,
        wake_reason=_wake_reason(message),
        cause=_cause(message, created_in_batch),
        work_item_id=None if wait_identity is None else wait_identity[0],
        registration_id=None if wait_identity is None else wait_identity[1],
        resolution_ids=message.data.resolution_ids
        if isinstance(message.data, WorkWaitResolved)
        else (),
    )


def _wait_identity(message: Message) -> tuple[WorkItemId, MessageId] | None:
    """The WorkItem and registration one wait-outcome fact is about, or None.

    Read from the fact itself, so the line states the same registration the
    Work state records under `active_wait`; a reader compares the two to see
    whether the notice is still about the wait the item holds.
    """

    name = message.meta.name
    if name not in (WORK_WAIT_RESOLVED, WORK_WAIT_DEADLINE_NOTICED):
        return None
    payload = _payload(message)
    if not isinstance(payload, WorkWaitResolved | WorkWaitDeadlineNoticed):
        raise ValueError(
            "work.transform._wait_identity: expected a wait outcome payload; "
            f"name={name!r}"
        )
    return payload.work_item_id, payload.registration_id


def _cause(
    message: Message,
    created_in_batch: dict[WorkItemId, WorkItemDefinition],
) -> WorkChangeCause:
    """Whose call made the transition one visible Work fact states.

    The one derivation, read from facts the batch already holds. The owner's own
    tool call is the only producer of a start, a completion and a `REQUESTED`
    cancellation (`TaskOwnedOperationExecutor._work_command`) and, with `AGENT`
    origin, of a create; the runtime produces a `RUNTIME` or `MAINTENANCE`
    create, a maintenance start in the batch that created its item, any
    cancellation with another reason, and every wait outcome.
    """

    name = message.meta.name
    if name == WORK_CREATED:
        origin = _created_work_item(message).origin
        return _cause_of_origin(origin)
    if name in (WORK_STARTED, WORK_COMPLETED):
        created_here = created_in_batch.get(_referenced_work_item_id(message))
        if created_here is not None:
            return _cause_of_origin(created_here.origin)
        return WorkChangeCause.OWNER_CALL
    if name == WORK_CANCELLED:
        cancelled = require_closed_frozen_model_instance(
            message.data,
            model_type=WorkCancelled,
            location="work.transform.cancelled",
        )
        if cancelled.reason is WorkCancellationReason.REQUESTED:
            return WorkChangeCause.OWNER_CALL
        return WorkChangeCause.RUNTIME
    return WorkChangeCause.RUNTIME


def _cause_of_origin(origin: WorkItemOrigin) -> WorkChangeCause:
    if origin is WorkItemOrigin.AGENT:
        return WorkChangeCause.OWNER_CALL
    return WorkChangeCause.RUNTIME


def _wake_reason(message: Message) -> WorkWaitWakeReason | None:
    """The structured reason a wait-outcome mailbox item states, or None."""

    if message.meta.name == WORK_WAIT_DEADLINE_NOTICED:
        return WorkWaitWakeReason.TIMEOUT
    if message.meta.name != WORK_WAIT_RESOLVED:
        return None
    payload = _payload(message)
    if isinstance(payload, WorkWaitResolved):
        return payload.wake_reason
    return None


def work_change_lines(
    messages: tuple[Message, ...],
    state: WorkState,
) -> tuple[ContextChangeLine, ...]:
    """One line per visible Work transition this batch commits.

    The goal is read from the state this decision already holds, so the line
    states which piece of work moved rather than an opaque `WorkItemId` the
    Agent has no address for. It is the goal as
    of the change: `work` and the WorkItem Handle remain the authorities
    for what the item is now.
    """

    visible = tuple(
        message for message in messages if message.meta.name in _VISIBLE_NAMES
    )
    created_in_batch = {
        definition.work_item_id: definition
        for definition in (
            _created_work_item(message)
            for message in visible
            if message.meta.name == WORK_CREATED
        )
    }
    return tuple(_change_line(message, state, created_in_batch) for message in visible)


__all__ = [
    "WorkLifecyclePayload",
    "work_change_lines",
    "work_message_owner_context_id",
]
