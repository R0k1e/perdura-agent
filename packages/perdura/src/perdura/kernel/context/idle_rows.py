"""Whether a Context has anything to do, asked of its rows.

An owner is what runs a Context: its code, its Inferences, its timers and its
sends. A Context in which nothing runs, waits or is due needs none. Every row
that asks for an owner is one an owner has not finished with, so the question
reads what is open and never what the Context did before. It knows the kinds
that only record something. A row of any other kind counts as work.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.communication.pending_requests import (
    dashboard_endpoints,
    unanswered_requests,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.events.firing_rows import a_firing_waits, waiting_firings
from perdura.kernel.context.events.models import HeldSubscription
from perdura.kernel.context.events.subscription_reads import sound_subscriptions
from perdura.kernel.context.failed_inference import failed_inference
from perdura.kernel.context.lost_inferences import has_begun
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.rows import (
    CHANNEL,
    CODE_RUN,
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    CONFIGURATION,
    CONFIGURATION_PART,
    CONTEXT,
    CONTEXT_KINDS,
    DELEGATION,
    ENDPOINT,
    EVENT_ACTION,
    EVENT_OCCURRENCE,
    GOAL_REVISION,
    GROUNDED_WRITE_VERSION,
    INFERENCE,
    INPUT,
    MEMBERSHIP,
    MESSAGE,
    NAMESPACE,
    NAMESPACE_VIEW,
    NOTE,
    OPERATION,
    PERMISSION_RULE,
    PLUGIN_BINDING,
    PLUGIN_CONFIGURATION,
    PLUGIN_DISABLED,
    READ_CURSOR,
    RECLAIM_ARCHIVE,
    REFERENCE,
    RESOURCE,
    RESOURCE_EXPORT,
    RESOURCE_GRANT,
    RESULT_PUBLICATION,
    RESULT_VERSION,
    SECRET_BINDING,
    SECRET_DISABLED,
    SECTION_ENTRY,
    SECTIONS,
    SETTINGS,
    SOURCE_READERS,
    SOURCE_VERSION_READER,
    SUBSCRIPTION,
    TURN,
    UNAVAILABLE_SOURCE,
    VALUE,
    WORK_ITEM,
    WORK_TERMINAL,
    WORKSPACE_GRANTS,
    context_of,
)
from perdura.kernel.delivery.send_rows import unread_failed_sends
from perdura.kernel.inbox.damaged_inputs import answers_lost_input, sound_inputs
from perdura.kernel.inbox.lost_input_notice import untold_inputs
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader, StoredKind
from pydantic import BaseModel

# Kinds with an end, and which rows of them have not reached it. A paused
# subscription fires nothing until a commit resumes it.
UNFINISHED_ROWS: dict[str, tuple[str, str]] = {
    INFERENCE.name: ("live", "1"),
    CODE_RUN_RECORD.name: ("live", "1"),
    OPERATION.name: ("open", "1"),
    SUBSCRIPTION.name: ("live", "1"),
    WORK_ITEM.name: ("live", "1"),
    DELEGATION.name: ("live", "1"),
    EVENT_OCCURRENCE.name: ("waits", "1"),
}

# Kinds that state what is, or what was: none of their rows waits for anything.
# The record of a CodeRun says whether it has settled, not its submission. An input is judged by whether it wakes the Agent.
RECORD_KINDS = frozenset(
    kind.name
    for kind in (
        CONTEXT,
        RECLAIM_ARCHIVE,
        GOAL_REVISION,
        SETTINGS,
        EVENT_ACTION,
        PLUGIN_BINDING,
        PLUGIN_CONFIGURATION,
        PLUGIN_DISABLED,
        SECRET_BINDING,
        SECRET_DISABLED,
        PERMISSION_RULE,
        RESOURCE_GRANT,
        WORKSPACE_GRANTS,
        SECTIONS,
        SECTION_ENTRY,
        NAMESPACE,
        NAMESPACE_VIEW,
        ENDPOINT,
        CHANNEL,
        MEMBERSHIP,
        READ_CURSOR,
        MESSAGE,
        INPUT,
        CONFIGURATION,
        CONFIGURATION_PART,
        NOTE,
        TURN,
        UNAVAILABLE_SOURCE,
        CODE_RUN,
        CODE_RUN_SETTLEMENT,
        CODE_RUN_ARCHIVE,
        RESULT_VERSION,
        RESULT_PUBLICATION,
        WORK_TERMINAL,
        RESOURCE,
        RESOURCE_EXPORT,
        REFERENCE,
        SOURCE_READERS,
        SOURCE_VERSION_READER,
        GROUNDED_WRITE_VERSION,
        VALUE,
    )
)

_DELIVERED = frozenset({MessageContentKind.TEXT, MessageContentKind.MEDIA})

# How the Inference ended that a control asks to go on.
_GOES_ON = {
    ContextControlAction.RESUME: InferencePhase.PAUSED,
    ContextControlAction.RETRY: InferencePhase.FAILED,
}


def work_at_hand(
    rows: RowReader, wakes: Callable[[InboxEntry | StoredRowInvalid], bool]
) -> str | None:
    """What a Context needs an owner for, or None when it can go without.

    `wakes` says whether an input nobody claimed wakes the Agent, also a damaged
    one of which it was not told.
    """

    context = context_of(rows)
    if context.lifecycle is ContextLifecycle.CLOSED:
        return None
    if context.lifecycle is not ContextLifecycle.OPEN:
        return "closing"
    for kind in CONTEXT_KINDS:
        if kind.name not in RECORD_KINDS and _unfinished(rows, kind):
            return kind.name
    if context.paused:
        # Nothing begins before a person resumes it.
        return None
    if any(map(wakes, (*sound_inputs(rows, "unclaimed"), *untold_inputs(rows)))):
        return INPUT.name
    if has_not_begun(rows):
        return "opening"
    if control_waits(rows):
        return "control"
    return None


def _unfinished(rows: RowReader, kind: StoredKind[BaseModel]) -> bool:
    """Whether a kind has a row without its end.

    A damaged row counts too, but for a firing that will never run.
    """

    if (lookup := UNFINISHED_ROWS.get(kind.name)) is None:
        return bool(rows.page(kind, RowPage(limit=1)))
    return rows.count(kind, *lookup) > 0 and (
        kind.name != EVENT_OCCURRENCE.name or a_firing_waits(rows)
    )


def awaits_nothing(
    rows: RowReader, *, waits_for: Callable[[HeldSubscription], bool] | None = None
) -> bool:
    """Whether nothing an Agent started can still bring it anything.

    No code, call, timer or trigger of its own is open, no work it delegated,
    and no card of it waits for the person. `waits_for` says of an open trigger
    whether it counts; every one does without it. A damaged one brings nothing.
    """

    return not (
        has_open_code(rows)
        or next(waiting_firings(rows), None) is not None
        or any(
            rows.count(kind, *UNFINISHED_ROWS[kind.name])
            for kind in (OPERATION, DELEGATION)
        )
        or any(
            waits_for is None or waits_for(record.subscription)
            for record in sound_subscriptions(rows)
        )
        or unanswered_requests(rows)
    )


def person_waits(rows: RowReader) -> bool:
    """Whether an idle Context still has something for the person.

    It is paused, watches for them while paused, failed and can be tried again,
    asked them something, could not send or was not read.
    """

    context = context_of(rows)
    return bool(
        context.paused
        or rows.count(SUBSCRIPTION, "paused", "1")
        or failed_inference(rows) is not None
        or any(
            isinstance(card.content, InteractionRequestContent)
            and card.content.context_id == context.context_id
            for card in unanswered_requests(rows)
        )
        # A failed send no Inference has read is the person's to see.
        or unread_failed_sends(rows)
        or _holds_unseen(rows)
    )


def _holds_unseen(rows: RowReader) -> bool:
    """Whether the Agent sent the person a Message they have not seen yet."""

    own = context_of(rows).context_id
    agents = {
        held.endpoint.endpoint_id
        for held in rows.all(ENDPOINT)
        if isinstance(held.endpoint.descriptor, ContextEndpointDescriptor)
        and held.endpoint.descriptor.context_id == own
    }
    readers = dashboard_endpoints(rows)
    channels = {
        member.channel_id
        for member in rows.all(MEMBERSHIP)
        if member.endpoint_id in readers
    }
    for channel_id in channels:
        seen = [
            cursor.through_index
            for reader in readers
            if (cursor := rows.get(READ_CURSOR, str(channel_id), str(reader)))
            is not None
        ]
        if any(
            posted.sender_endpoint_id in agents and posted.content.kind in _DELIVERED
            for _, posted in rows.page(
                MESSAGE,
                RowPage(
                    lookup=("channel", str(channel_id)), after=max(seen, default=None)
                ),
            )
        ):
            return True
    return False


def has_not_begun(rows: RowReader) -> bool:
    """Whether it was created to do something and no Inference ran yet."""

    context = context_of(rows)
    if context.creation_message_id is None and (
        context.creation_requires_activation
        or context.layer is AgentRole.PERSONAL
        or not context.instructions.strip()
    ):
        return False
    return not has_begun(rows)


def control_waits(rows: RowReader) -> bool:
    """Whether a person asked an Inference to go on and none has yet."""

    context = context_of(rows)
    if context.control_action is None or rows.keys(
        # A message that arrived with the control may lead that Inference.
        INFERENCE,
        "request",
        str(context.control_message_id),
    ):
        return False
    ended = _GOES_ON.get(context.control_action)
    named = (
        rows.sound_row(INFERENCE, str(context.control_inference_id)),
        *rows.sound_where(INFERENCE, "legacy_run", str(context.control_execution_id)),
    )
    return ended is not None and any(
        inference is not None
        and inference.lifecycle is not None
        and inference.lifecycle.phase is ended
        and not rows.keys(INFERENCE, "continues", str(inference.origin.operation_id))
        and not answers_lost_input(rows, inference)
        for inference in named
    )


__all__ = [
    "RECORD_KINDS",
    "UNFINISHED_ROWS",
    "awaits_nothing",
    "control_waits",
    "has_not_begun",
    "person_waits",
    "work_at_hand",
]
