"""Exact Context-change notices on Work transitions and Step admission."""

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.change import CONTEXT_CHANGED, ContextChanged
from perdura.kernel.context.work.models import WorkCompleted, WorkCreated, WorkStarted
from perdura.kernel.messaging.projected_identity import projected_id
from perdura.kernel.run.admission_wait_facts import admission_wait_id
from perdura.kernel.run.messages import StepStarted
from perdura.primitive.identities import MessageId, RuntimeComponentId

_CONTEXT_CHANGE_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:job"),
)


def context_change_view(
    anchor: Message, ordinal: int, payload: ContextChanged, *, cause: MessageId
) -> Message:
    return Message(
        meta=anchor.meta.model_copy(
            update={
                "id": projected_id(anchor.meta.id, "context_change", ordinal),
                "name": CONTEXT_CHANGED,
                "source": _CONTEXT_CHANGE_SOURCE,
                "caused_by": cause,
                "reply_to": None,
            }
        ),
        data=payload,
    )


def context_change_slot(anchor: Message, ordinal: int) -> Message | None:
    data = anchor.data
    if isinstance(data, StepStarted) and ordinal < len(data.wait_resolutions):
        change = data.wait_resolutions[ordinal].context_change
        cause = admission_wait_id(anchor.meta.id, ordinal)
    elif isinstance(data, WorkCreated | WorkStarted | WorkCompleted) and ordinal == 0:
        change = data.context_change
        cause = anchor.meta.id
    else:
        return None
    if change is None:
        return None
    return context_change_view(anchor, ordinal, change, cause=cause)


def context_change_views(anchor: Message) -> tuple[Message, ...]:
    count = (
        len(anchor.data.wait_resolutions) if isinstance(anchor.data, StepStarted) else 1
    )
    return tuple(
        view
        for ordinal in range(count)
        if (view := context_change_slot(anchor, ordinal)) is not None
    )
