"""Exact Context-change notices on Work transitions."""

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.change import CONTEXT_CHANGED, ContextChanged
from perdura.kernel.context.work.models import WorkCompleted, WorkCreated, WorkStarted
from perdura.kernel.messaging.projected_identity import projected_id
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
    if not isinstance(data, WorkCreated | WorkStarted | WorkCompleted) or ordinal != 0:
        return None
    change = data.context_change
    if change is None:
        return None
    return context_change_view(anchor, ordinal, change, cause=anchor.meta.id)


def context_change_views(anchor: Message) -> tuple[Message, ...]:
    view = context_change_slot(anchor, 0)
    return () if view is None else (view,)
