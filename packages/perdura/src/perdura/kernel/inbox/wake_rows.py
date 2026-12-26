"""Whether an input nobody claimed wakes the Agent, asked of the rows.

The wake table says which inputs wake; this applies it to one input of a
Context. The Host asks it to decide what runs next and whether a Context needs
an owner at all, so both always agree. It reads rows alone and needs no owner.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import MessageVisibilityContext
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    parse_endpoint_id,
)
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    FileEventSource,
    MessageEventSource,
    RuntimeEventSourceSpec,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import ContextGoalIdentity
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeRunStillRunning,
    InferencePhase,
)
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
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    DELEGATION,
    GOAL_REVISION,
    INFERENCE,
    MEMBERSHIP,
    MESSAGE,
    OPERATION,
    WORK_ITEM,
    context_of,
)
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.context.skill.commands import (
    RUN_SKILL_ACTIVATED,
    RUN_SKILL_DEACTIVATED,
    RunSkillActivated,
    RunSkillDeactivated,
)
from perdura.kernel.inbox.claims import input_message
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.wake_table import InboxInputKind, input_wakes
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.delivery_wake import wake_admits
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_DECODABLE_VERSIONS,
    decode_handle_ready,
)
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import EndpointId


def entry_wakes(
    rows: RowReader,
    entry: InboxEntry,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Whether this input wakes the model of its Context, as its rows are now."""

    if entry.claimed:
        # A coroutine, a subscription or the router took it before the model.
        return False
    if refusing_damage(rows, entry) is not None:
        return False
    name = entry.name
    if name in CALL_END_MESSAGE_NAMES:
        # Only a call nobody awaited any more became an input of its own, and
        # the end of a send its sender has to know.
        return input_wakes(InboxInputKind.UNAWAITED_RESULT)
    if name == CONTEXT_MESSAGE_RECEIVED:
        return input_message(rows, entry).sender_endpoint_id != _own_endpoint(rows)
    if name == MESSAGE_POSTED:
        return _posted_message_wakes(rows, entry)
    if (
        (
            name in SOURCE_FAILURE_MESSAGE_NAMES
            and work_has_ended(rows)
            and not _watches_the_source(rows, entry, definitions)
        )
        or (
            name in {RUN_SKILL_ACTIVATED, RUN_SKILL_DEACTIVATED}
            and not _changed_a_begun_run(rows, entry, definitions)
        )
        or (name == CODE_RUN_SETTLED and not _settlement_is_news(rows, entry))
        or (name == CODE_RUN_STILL_RUNNING and not _still_runs(rows, entry))
        or (name == HANDLE_READY and _restates_to_a_resting_agent(rows, entry))
    ):
        return False
    if not definitions.has_visibility(name):
        return True
    _, message = entry.message(definitions)
    context = context_of(rows)
    return wake_admits(
        definitions.resolve_visibility(name).wake,
        message,
        # No wake condition reads more than the message and the Context's id.
        MessageVisibilityContext(
            context_id=context.context_id, committed_state=context
        ),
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
    if rows.where(INFERENCE, "live", "1"):
        return False
    ended = rows.page(
        INFERENCE, RowPage(lookup=("ended_turn", "1"), limit=1, newest_first=True)
    )
    if (
        not ended
        or (lifecycle := ended[0][1].lifecycle) is None
        or lifecycle.phase not in {InferencePhase.SUCCEEDED, InferencePhase.FAILED}
    ):
        return False
    return not (
        has_open_code(rows)
        or rows.count(WORK_ITEM, "live", "1")
        or rows.count(DELEGATION, "live", "1")
        or any(
            isinstance(call.origin, CodeRunOperationOrigin)
            for call in rows.where(OPERATION, "open", "1")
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
        _depends_on(rows, record.subscription.source, source)
        for record in sound_subscriptions(rows)
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
        and record.subscription.owner_context_id == own
    )


def _depends_on(
    rows: RowReader, watched: RuntimeEventSourceSpec, source: SourceIdentity
) -> bool:
    if isinstance(watched, FileEventSource):
        return source.kind is SourceKind.FILE_EVENTS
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


def _own_endpoint(rows: RowReader) -> EndpointId:
    return context_endpoint_id(context_of(rows).context_id)


def _posted_message_wakes(rows: RowReader, entry: InboxEntry) -> bool:
    """Whether a Message posted in this Context's store is news to its Agent.

    What this Agent posts itself is no input: the next inference reads it in
    its tail. A post of a Run recorded before native execution still wakes.
    """

    message = input_message(rows, entry)
    origin = message.origin
    if origin is None:
        return message.sender_endpoint_id != _own_endpoint(rows)
    return (origin.context_id, origin.run_id) != (context_of(rows).context_id, None)


def _changed_a_begun_run(
    rows: RowReader, entry: InboxEntry, definitions: EffectiveMessageDefinitionRegistry
) -> bool:
    """Whether a Skill changed in a released Run that had begun.

    The admission of a Run activated the Skills it carried on, and that Run
    read them in its prompt.
    """

    _, change = entry.message(definitions)
    return isinstance(change.data, RunSkillActivated | RunSkillDeactivated) and bool(
        rows.where(INFERENCE, "legacy_run", str(change.data.run_id))
    )


def _settlement_is_news(rows: RowReader, entry: InboxEntry) -> bool:
    settlement = settlement_of(rows, entry.body)
    return settlement.wakes and settlement.claim.goal_revision == _goal(rows)


def _still_runs(rows: RowReader, entry: InboxEntry) -> bool:
    """A reminder about a CodeRun that has since settled says nothing new."""

    reminder = CodeRunStillRunning.model_validate(entry.body)
    claim = rows.get(CODE_RUN_CLAIM, str(reminder.claim_id))
    return claim is not None and claim.goal_revision == _goal(rows)


def _restates_to_a_resting_agent(rows: RowReader, entry: InboxEntry) -> bool:
    """Whether a readiness only restates a result that settled before it.

    A creator's call for a child settles at the child's first outcome; each
    later one is such a readiness. Personal hears every outcome of a Workspace
    it opened, and an Agent that runs reads it anyway.
    """

    if (
        context_of(rows).layer is AgentRole.PERSONAL
        or entry.schema_version not in HANDLE_READY_DECODABLE_VERSIONS
        or rows.where(INFERENCE, "live", "1")
    ):
        return False
    ready = decode_handle_ready(entry.body, schema_version=entry.schema_version)
    if not isinstance(ready.identity, ContextGoalIdentity):
        return False
    call = rows.get(OPERATION, str(ready.operation_id))
    return (
        call is not None
        and call.terminal_message_id is not None
        and entry.meta.caused_by != call.terminal_message_id
    )


def _goal(rows: RowReader) -> int:
    revision = rows.get(GOAL_REVISION, "singleton")
    return 0 if revision is None else revision.value


__all__ = ["entry_wakes", "work_has_ended"]
