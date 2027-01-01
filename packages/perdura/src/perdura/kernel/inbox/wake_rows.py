"""Whether an input nobody claimed wakes the Agent, asked of the rows.

This is the one place that decides it. The Host asks it for what runs next and
for whether a Context needs an owner at all, so both always agree. It reads rows
alone and needs no owner.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    parse_endpoint_id,
)
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    FileEventSource,
    MessageEventSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import (
    InferencePhase,
)
from perdura.kernel.context.events.models import HeldSubscription
from perdura.kernel.context.events.source_failure import (
    SOURCE_FAILURE_MESSAGE_NAMES,
    SourceIdentity,
    SourceKind,
    SourceRestored,
    SourceUnavailable,
)
from perdura.kernel.context.events.subscription_reads import sound_subscriptions
from perdura.kernel.context.flag_rows import refusing_damage
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.rows import (
    DELEGATION,
    MEMBERSHIP,
    MESSAGE,
    OPERATION,
    WORK_ITEM,
    active_inference,
    context_of,
    last_ended_turn,
)
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.rows import RowReader


def entry_wakes(
    rows: RowReader,
    entry: InboxEntry,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Whether this input wakes the Agent: it does unless something took it.

    One whose work does not read waits for that row. What a source says about
    itself waits for the next input when the Agent is done and does not watch it.
    """

    return (
        not entry.claimed
        and refusing_damage(rows, entry) is None
        and not (
            entry.name in SOURCE_FAILURE_MESSAGE_NAMES
            and work_has_ended(rows)
            and not _watches_the_source(rows, entry, definitions)
        )
    )


def work_has_ended(rows: RowReader) -> bool:
    """Whether a Workspace or child Agent is done, with nothing of its own open.

    Its last turn answered or failed, and no code, call, WorkItem or delegated
    task of it is open. Such an Agent reads what a source reports about itself
    with its next input, unless it watches that source: a connection that keeps
    failing would otherwise cost a model request for every failure. A person talks to Personal directly, so
    Personal is never done this way, nor is an Agent that has not begun.
    """

    if context_of(rows).layer is AgentRole.PERSONAL:
        return False
    if active_inference(rows) is not None:
        return False
    last = last_ended_turn(rows)
    if (
        last is None
        or (lifecycle := last.lifecycle) is None
        or lifecycle.phase not in {InferencePhase.SUCCEEDED, InferencePhase.FAILED}
    ):
        return False
    return not (
        has_open_code(rows)
        or rows.count(WORK_ITEM, *WORK_ITEM.unfinished)
        or rows.count(DELEGATION, *DELEGATION.unfinished)
        or any(
            isinstance(call.origin, CodeRunOperationOrigin)
            for call in rows.where(OPERATION, *OPERATION.unfinished)
        )
    )


def _watches_the_source(
    rows: RowReader, entry: InboxEntry, definitions: EffectiveMessageDefinitionRegistry
) -> bool:
    """Whether the Agent waits on the source that went away or came back.

    It does while an active subscription of its own depends on that source:
    nothing else would tell it that what it watches for cannot arrive. Each
    episode states both facts once, however often the source is retried.
    """

    _, message = entry.message(definitions)
    if not isinstance(message.data, SourceUnavailable | SourceRestored):
        return False
    source = message.data.source
    own = context_of(rows).context_id
    return any(
        _depends_on(rows, record.subscription, source)
        for record in sound_subscriptions(rows)
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
        and record.subscription.owner_context_id == own
    )


def _depends_on(
    rows: RowReader, subscription: HeldSubscription, source: SourceIdentity
) -> bool:
    watched = subscription.source
    if isinstance(watched, FileEventSource):
        return source.kind is SourceKind.FILE_EVENTS and source.name in {
            "",
            str(subscription.subscription_id),
        }
    if not isinstance(watched, MessageEventSource) or source.kind is not SourceKind.IM:
        return False
    if watched.sender is not None:
        return _is_reached_through(watched.sender, source)
    channel = watched.channel
    if channel is None:
        answered = rows.get(MESSAGE, str(watched.reply_to))
        channel = None if answered is None else str(answered.channel_id)
    return channel is not None and any(
        _is_reached_through(member.endpoint_id, source)
        for member in rows.where(MEMBERSHIP, "channel", channel)
    )


def _is_reached_through(endpoint_id: str, connection: SourceIdentity) -> bool:
    endpoint = parse_endpoint_id(endpoint_id)
    return (
        endpoint is not None
        and endpoint.kind is EndpointKind.IM
        and endpoint.platform == connection.platform
        and endpoint.connection == connection.name
    )


__all__ = ["entry_wakes", "work_has_ended"]
