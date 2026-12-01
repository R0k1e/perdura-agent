"""How one change to a Task inbox is admitted without reading its history.

`RunInboxState.admit_change` asks these: each invariant the inbox's full
validator states -- unique frames, unique Task/Message deliveries, exact frame
references, log-position order -- is a statement about one key or one
neighbour, so it is decided over the members inside the changed spans and the
index carried to the result.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.kernel.run.inbox_index import (
    InboxIndex,
    build_inbox_index,
    frame_named_operation,
)
from perdura.primitive.identity_span import IdentitySpan, IncrementalStateDiverged

if TYPE_CHECKING:
    from perdura.kernel.run.inbox_models import (
        RunInboxDelivery,
        RunInboxState,
    )


def require_admissible(
    previous: RunInboxState,
    admitted: RunInboxState,
    *,
    index: InboxIndex,
    frame_span: IdentitySpan | None,
    delivery_span: IdentitySpan | None,
) -> None:
    """Refuse exactly what `_validate_state` refuses, reading only the change."""

    arrived_frames = (
        ()
        if frame_span is None
        else admitted.frames[frame_span.start : frame_span.resulting_stop]
    )
    left_frames = (
        ()
        if frame_span is None
        else previous.frames[frame_span.start : frame_span.previous_stop]
    )
    arrived_deliveries = (
        ()
        if delivery_span is None
        else admitted.deliveries[delivery_span.start : delivery_span.resulting_stop]
    )
    left_deliveries = (
        ()
        if delivery_span is None
        else previous.deliveries[delivery_span.start : delivery_span.previous_stop]
    )
    if len(index.frame_at) != len(admitted.frames):
        raise ValueError(
            "RunInboxState.frames: expected unique MessageIds; "
            f"arriving={tuple(frame.message_id for frame in arrived_frames)!r}"
        )
    if len(index.delivery_at) != len(admitted.deliveries):
        raise ValueError(
            "RunInboxState.deliveries: expected unique Task/Message identities; "
            "arriving="
            f"{tuple((item.run_id, item.message_id) for item in arrived_deliveries)!r}"
        )
    touched = {
        *(frame.message_id for frame in (*arrived_frames, *left_frames)),
        *(delivery.message_id for delivery in (*arrived_deliveries, *left_deliveries)),
    }
    missing = sorted(
        message_id
        for message_id in touched
        if message_id in index.deliveries_of_message
        and message_id not in index.frame_at
    )
    if missing:
        raise ValueError(
            "RunInboxState: every delivery requires its canonical frame; "
            f"missing_frames={missing!r}"
        )
    if delivery_span is not None:
        _require_log_order(admitted.deliveries, delivery_span)


def keys_alike(
    candidate: RunInboxState,
    admitted: RunInboxState,
    frame_span: IdentitySpan | None,
    delivery_span: IdentitySpan | None,
) -> bool:
    """Whether validation kept every value the inbox index is keyed by.

    Outside the spans the two hold the same objects; inside them the
    admitted members are the validated copies of the candidate's.
    """

    if len(candidate.frames) != len(admitted.frames) or len(
        candidate.deliveries
    ) != len(admitted.deliveries):
        return False
    if frame_span is not None:
        for position in range(frame_span.start, frame_span.resulting_stop):
            built, validated = candidate.frames[position], admitted.frames[position]
            if built is not validated and (
                built.message_id != validated.message_id
                or built.meta.name != validated.meta.name
                or built.meta.reply_to != validated.meta.reply_to
                or frame_named_operation(built) != frame_named_operation(validated)
            ):
                return False
    if delivery_span is not None:
        for position in range(delivery_span.start, delivery_span.resulting_stop):
            built_delivery = candidate.deliveries[position]
            validated_delivery = admitted.deliveries[position]
            if built_delivery is not validated_delivery and (
                built_delivery.run_id != validated_delivery.run_id
                or built_delivery.message_id != validated_delivery.message_id
                or built_delivery.phase is not validated_delivery.phase
                or built_delivery.reserved_by_step_id
                != validated_delivery.reserved_by_step_id
            ):
                return False
    return True


def _require_log_order(
    deliveries: tuple[RunInboxDelivery, ...],
    span: IdentitySpan,
) -> None:
    first = max(span.start - 1, 0)
    last = min(span.resulting_stop + 1, len(deliveries))
    positions = tuple(delivery.position for delivery in deliveries[first:last])
    if positions != tuple(sorted(positions)):
        raise ValueError(
            "RunInboxState.deliveries: expected log-position order; "
            f"positions={positions!r}"
        )


def require_index_equals_rebuilt(inbox: RunInboxState, carried: InboxIndex) -> None:
    rebuilt = build_inbox_index(inbox.frames, inbox.deliveries)
    if rebuilt != carried:
        raise IncrementalStateDiverged(
            "RunInboxState: the index carried through a change differs from "
            "the one rebuilt from the whole inbox"
        )


__all__ = [
    "keys_alike",
    "require_admissible",
    "require_index_equals_rebuilt",
]
