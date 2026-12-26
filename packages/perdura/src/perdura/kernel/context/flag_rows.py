"""Which request's flags the work opened for one input runs under.

A person's message starts a request of its own, under the Instance's settings.
Every other input continues work, so it carries the sandbox and approval of
the request that started that work, until the goal changes. `INPUT_FLAGS`
names each kind of input once and says where it takes them from.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from functools import partial
from typing import get_args

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, RequestFlags
from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscriptionStatus,
    FireEventTimer,
    RecordExternalEventFire,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    EndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunId,
    CodeRunLimit,
    CodeRunRecord,
    CodeRunSettled,
    CodeRunStillRunning,
    InferenceAdmission,
    InferenceContextFull,
)
from perdura.kernel.context.creation import AGENT_NOT_CREATED
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_LOST,
    DELEGATION_OWNER_STOPPED,
    DELEGATION_SETTLED,
    WORK_CANCEL_REQUESTED,
    WORK_IDLE_REMINDED,
    DelegationOwnerLost,
    DelegationOwnerStopped,
    DelegationSettled,
    ReceiveDelegation,
    WorkCancelRequested,
    WorkIdleReminded,
)
from perdura.kernel.context.events.commands import RecordMissedEventTimer
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.models import EventFired, EventTimerMissed
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
from perdura.kernel.context.events.subscription_reads import (
    sound_subscription,
    sound_subscriptions,
)
from perdura.kernel.context.lost_inferences import has_begun, newest_inference
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.received_message import (
    ReceiveContextMessage,
)
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    DELEGATION,
    ENDPOINT,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
    SETTINGS,
    WORK_ITEM,
    active_inference,
    context_of,
)
from perdura.kernel.delivery.sends import send_of
from perdura.kernel.inbox.claims import find_input, is_opening_input
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.lost_input_notice import INPUT_UNREADABLE, InputUnreadable
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.operation.handle_ready import HANDLE_READY, decode_handle_ready
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.runtime_projection import narrower_sandbox, narrowest_flags
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import (
    MessageId,
    OperationId,
    RunId,
    SubscriptionId,
    WorkItemId,
)
from pydantic import JsonValue

# An input that starts a request of its own.
_OWN = RequestFlags()

# What code may do whose request does not read.
_NARROWEST = RequestFlags(sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER)

# ``never`` refuses what ``on-request`` may ask for.
_APPROVAL_ORDER = (ApprovalPolicy.NEVER, ApprovalPolicy.ON_REQUEST)

# What brings a Context an input from outside its own work.
Arriving = (
    PostCommunicationMessage
    | ReceiveContextMessage
    | ReceiveDelegation
    | RecordExternalEventFire
    | FireEventTimer
    | RecordMissedEventTimer
)
ARRIVING = get_args(Arriving)

# How many CodeRuns one step of a walk back reads.
_WALK = 32

# What states the flags of one input: flags of its own, or the Inference it
# goes on from. The narrowest of several counts; none means the input names no
# source.
_Source = RequestFlags | InferenceAdmission
_Sources = tuple[_Source, ...]


def carried_flags(
    rows: RowReader, input_message_id: MessageId | None, *, instance: RequestFlags
) -> RequestFlags:
    """The flags of the Inference that answers this input."""

    return narrowest_flags(
        (_source_flags(rows, item) for item in _sources(rows, input_message_id)),
        instance=instance,
    )


def arriving_flags(
    rows: RowReader, arriving: Arriving, *, instance: RequestFlags
) -> RequestFlags | None:
    """The flags `carried_flags` gives an input that is about to be stored.

    None when it starts no Inference, or when its Command will refuse it. One
    that belongs to a damaged Inference is kept, and waits as `refusing_damage`
    says.
    """

    try:
        sources = _arriving(rows, arriving)
        if sources is None:
            return None
        if _is_first_request(rows):
            sources = (_opening_flags(rows),)
        sources = sources or _unnamed_sources(rows)
    except StoredRowInvalid as damage:
        if damage.kind != INFERENCE.name:
            raise
        return None
    return narrowest_flags(
        (_source_flags(rows, item) for item in sources), instance=instance
    )


def _arriving(rows: RowReader, arriving: Arriving) -> _Sources | None:
    match arriving:
        case PostCommunicationMessage():
            return _arriving_post(rows, arriving.message)
        case ReceiveContextMessage():
            return _arriving_copy(rows, arriving)
        case ReceiveDelegation():
            return _arriving_delegation(rows, arriving)
        case RecordExternalEventFire():
            return _arriving_event(rows, arriving.subscription_id)
        case FireEventTimer() | RecordMissedEventTimer():
            waiting = sound_subscriptions(
                rows, RowPage(lookup=("schedule", str(arriving.schedule_id)))
            )
            return (
                _arriving_event(rows, waiting[0].subscription.subscription_id)
                if waiting
                else None
            )


def _arriving_post(
    rows: RowReader, message: PostedCommunicationMessage
) -> _Sources | None:
    endpoint = rows.get(ENDPOINT, str(message.sender_endpoint_id))
    if (
        endpoint is None
        or isinstance(message.content, InteractionRequestContent)
        or message.addressing is not MessageAddressing.DIRECTED
        or message.sender_endpoint_id
        == context_endpoint_id(context_of(rows).context_id)
    ):
        return None
    return _said(rows, endpoint.endpoint.descriptor, message)


def _arriving_copy(rows: RowReader, data: ReceiveContextMessage) -> _Sources | None:
    sender = next(
        (
            endpoint.descriptor
            for endpoint in data.endpoints
            if endpoint.endpoint_id == data.message.sender_endpoint_id
        ),
        None,
    )
    if sender is None or _damaged(rows, _delegation_answered(rows, data.message)):
        # Without its delegation it is kept, and waits as `refusing_damage` says:
        # refused here it would hold up all that its sender says after it.
        return None
    return _said(rows, sender, data.message)


def _arriving_delegation(rows: RowReader, data: ReceiveDelegation) -> _Sources:
    asked = data.delegation
    if asked.delegator_context_id is None:
        return (asked.request_flags or _OWN,)
    if context_of(rows).layer is not AgentRole.CHILD:
        return (_OWN,)
    return (_OWN, asked.request_flags or _OWN)


def _arriving_event(
    rows: RowReader, subscription_id: SubscriptionId
) -> _Sources | None:
    record = sound_subscription(rows, subscription_id)
    if (
        record is None
        or record.status is not EventSubscriptionStatus.ACTIVE
        # Its function takes the event, and no Inference is started for it.
        or record.subscription.action is not None
        or record.subscription.owner_context_id != context_of(rows).context_id
    ):
        return None
    return _subscription(rows, subscription_id)


def posted_flags(
    rows: RowReader, posted: PostedCommunicationMessage
) -> RequestFlags | None:
    """The flags of this Agent's work that posted one message, if it is known."""

    if posted.code_run_id is not None:
        record = rows.get(CODE_RUN_RECORD, str(posted.code_run_id))
        if record is not None and record.limit is not None:
            return record.limit.flags
    try:
        source = next(iter(_author_sources(rows, posted.message_id)), None)
    except StoredRowInvalid as damage:
        if damage.kind != INFERENCE.name:
            raise
        return _NARROWEST
    return None if source is None else _source_flags(rows, source)


def code_run_flags(rows: RowReader, record: CodeRunRecord) -> RequestFlags:
    """The flags this code runs under: its request's, or those it was limited to.

    They stay its own when the goal changes: a call that outlived its code is
    judged by the request it was made for. When the row of that Inference is
    damaged nobody knows what it was allowed, so the code may do the least.
    """

    if record.limit is not None:
        return record.limit.flags
    try:
        source = next(iter(_code(rows, record.code_run_id)), _OWN)
    except StoredRowInvalid as damage:
        if damage.kind != INFERENCE.name:
            raise
        return _NARROWEST
    return source if isinstance(source, RequestFlags) else source.request_flags


def submitted_flags(
    rows: RowReader, code_run_id: CodeRunId
) -> tuple[RequestFlags, str | None]:
    """The flags one CodeRun runs under, and why its request allowed it more."""

    return _with_reason(rows, rows.get(CODE_RUN_RECORD, str(code_run_id)))


def code_call_flags(
    rows: RowReader, operation_id: OperationId
) -> tuple[RequestFlags, str | None]:
    """The same for one call of code, also after that code ended."""

    operation = rows.get(OPERATION, str(operation_id))
    origin = None if operation is None else operation.origin
    if not isinstance(origin, CodeRunOperationOrigin):
        raise ValueError("Only a call of code has the flags of its CodeRun")
    made_by = rows.where(CODE_RUN_RECORD, "claim", str(origin.claim_message_id))
    return _with_reason(rows, made_by[-1] if made_by else None)


def _with_reason(
    rows: RowReader, record: CodeRunRecord | None
) -> tuple[RequestFlags, str | None]:
    if record is None:
        raise LookupError("The CodeRun whose flags are asked for has no record")
    if record.limit is None:
        return code_run_flags(rows, record), None
    beside = rows.get(CODE_RUN_RECORD, str(record.limit.beside))
    title = "" if beside is None or beside.title is None else f" ({beside.title!r})"
    return record.limit.flags, (
        f"CodeRun {record.limit.beside}{title} has narrower permissions and was "
        "running when this code started, so this code has them too. Code submitted "
        "after that CodeRun has ended is not limited by it."
    )


def limit_beside_running_code(
    rows: RowReader, flags: RequestFlags, *, instance: RequestFlags
) -> CodeRunLimit | None:
    """What narrower code that runs now takes from code submitted beside it.

    One process runs all of a Context's code, so code with wider flags starts
    at once under the narrower ones instead of waiting for that code to end.
    """

    limit: CodeRunLimit | None = None
    for claim in rows.all(CODE_RUN_CLAIM):
        record = rows.get(CODE_RUN_RECORD, str(claim.code_run_id))
        held = _OWN if record is None else code_run_flags(rows, record)
        approval = flags.approval or instance.approval
        other_approval = held.approval or instance.approval
        update: dict[str, SandboxMode | ApprovalPolicy] = {}
        if narrower_sandbox(held, flags, instance=instance) and (
            sandbox := held.sandbox or instance.sandbox
        ):
            update["sandbox"] = sandbox
        if (
            approval is not None
            and other_approval is not None
            and _APPROVAL_ORDER.index(other_approval) < _APPROVAL_ORDER.index(approval)
        ):
            update["approval"] = other_approval
        if update:
            flags = flags.model_copy(update=update)
            limit = CodeRunLimit(flags=flags, beside=claim.code_run_id)
    return limit


def _sources(rows: RowReader, input_message_id: MessageId | None) -> _Sources:
    if _is_first_request(rows) or (
        input_message_id is not None and is_opening_input(rows, input_message_id)
    ):
        return (_opening_flags(rows),)
    if input_message_id is None:
        return (_OWN,)
    return _input_sources(rows, input_message_id) or _unnamed_sources(rows)


def _is_first_request(rows: RowReader) -> bool:
    return not has_begun(rows) and context_of(rows).layer is not AgentRole.CHILD


def _unnamed_sources(rows: RowReader) -> _Sources:
    """The sources of an input that names none, as older records have it.

    Its work may be any that has not ended, or the latest. When the latest does
    not read, the input waits for the next Inference, which a new message starts.
    """

    last = newest_inference(rows)
    if isinstance(last, StoredRowInvalid):
        raise last
    active = active_inference(rows)
    open_work = (
        *(
            partial(_code, rows, claim.code_run_id)
            for claim in rows.all(CODE_RUN_CLAIM)
        ),
        *(
            partial(_call, rows, operation)
            for operation in rows.where(OPERATION, "open", "1")
        ),
    )
    return (
        _OWN,
        *(() if last is None else (last,)),
        *(() if active is None else (active,)),
        *(source for named in open_work for source in _sound(named)),
    )


def _sound(named: Callable[[], _Sources]) -> _Sources:
    """These sources, or none when their Inference does not read."""

    try:
        return named()
    except StoredRowInvalid as damage:
        if damage.kind != INFERENCE.name:
            raise
        return ()


def _opening_flags(rows: RowReader) -> RequestFlags:
    """What the creation stated for its own request, never a later setting."""

    context = context_of(rows)
    if context.permission_goal_epoch != INITIAL_PERMISSION_GOAL_EPOCH or not (
        (
            context.creation_requires_activation
            and context.creation_message_id is not None
        )
        or context.layer is AgentRole.CHILD
    ):
        return _OWN
    settings = rows.get(SETTINGS, "singleton") or ExecutionSettings()
    return RequestFlags(sandbox=settings.sandbox, approval=settings.approval)


def _source_flags(rows: RowReader, source: _Source) -> RequestFlags:
    if isinstance(source, RequestFlags):
        return source
    return (
        source.request_flags
        if source.permission_goal_epoch == context_of(rows).permission_goal_epoch
        else _OWN
    )


def _of_run(rows: RowReader, run_id: RunId | str | None) -> _Sources:
    """The Inference a Run recorded before native execution was converted to."""

    return () if run_id is None else rows.where(INFERENCE, "legacy_run", str(run_id))


def _inference(rows: RowReader, inference_id: OperationId) -> _Sources:
    admission = rows.get(INFERENCE, str(inference_id))
    if admission is None:
        raise ValueError("The input's originating Inference is absent")
    return (admission,)


def _input_sources(rows: RowReader, input_id: MessageId) -> _Sources:
    entry = rows.get(INPUT, str(input_id))
    posted = rows.get(
        MESSAGE, str(input_id if entry is None else entry.source_message_id)
    )
    if posted is not None:
        return _message(rows, posted)
    context = context_of(rows)
    if input_id == context.control_message_id:
        if context.control_inference_id is not None:
            return _inference(rows, context.control_inference_id)
        return _of_run(rows, context.control_execution_id)
    ended = rows.where(INFERENCE, "ended_by", str(input_id))
    if ended:
        return ended[-1:]
    entry = find_input(rows, input_id)
    if entry is None:
        return ()
    named = {**_RELEASED_INPUT_FLAGS, **INPUT_FLAGS}.get(entry.name, _call_named_by)
    return () if named is None else named(rows, entry)


def _message(rows: RowReader, posted: PostedCommunicationMessage) -> _Sources:
    endpoint = rows.get(ENDPOINT, str(posted.sender_endpoint_id))
    if endpoint is None and not isinstance(posted.content, InteractionResponseContent):
        raise ValueError("A posted Message requires its sender's endpoint")
    return _said(
        rows,
        None if endpoint is None else endpoint.endpoint.descriptor,
        posted,
    )


def _said(
    rows: RowReader,
    sender: EndpointDescriptor | None,
    message: PostedCommunicationMessage,
) -> _Sources:
    stated = message.request_flags
    if isinstance(message.content, InteractionResponseContent):
        # An answer to a card goes on with the work that asked.
        return _asked(rows, message)
    if not isinstance(sender, ContextEndpointDescriptor):
        return (stated or _OWN,)
    context = context_of(rows)
    from_parent = sender.context_id == context.parent_context_id
    # A child and its parent share one Workspace; Personal shares none.
    shared = (
        context.layer is AgentRole.CHILD
        if from_parent
        else context.layer is not AgentRole.PERSONAL
    )
    stated = stated if shared else _OWN
    if from_parent:
        return (_OWN, stated or _OWN)
    # Another Agent goes on with the work that asked it, within the flags of
    # the work it sent this from.
    asked = _asked(rows, message)
    if stated is None:
        return asked
    if stated.stated:
        return (*(asked or (_OWN,)), stated)
    return asked or (_OWN,)


def _asked(rows: RowReader, message: PostedCommunicationMessage) -> _Sources:
    """The sources of the message this one answers."""

    return () if message.reply_to is None else _author_sources(rows, message.reply_to)


def _code(rows: RowReader, code_run_id: CodeRunId | None) -> _Sources:
    record = (
        None if code_run_id is None else rows.get(CODE_RUN_RECORD, str(code_run_id))
    )
    if record is None:
        return ()
    if record.inference_id is not None:
        return _inference(rows, record.inference_id)
    if record.subscription_id is not None:
        return _subscription(rows, record.subscription_id)
    return _of_run(rows, record.run_id)


def _call(rows: RowReader, operation: NativeOperationRecord | None) -> _Sources:
    if operation is None:
        return ()
    if not isinstance(origin := operation.origin, CodeRunOperationOrigin):
        return _of_run(rows, operation.run_id)
    return next(
        (
            _code(rows, record.code_run_id)
            for record in rows.where(
                CODE_RUN_RECORD, "claim", str(origin.claim_message_id)
            )
        ),
        (),
    )


def _subscription(rows: RowReader, subscription_id: SubscriptionId) -> _Sources:
    """The flags the subscription recorded, else those of what registered it."""

    record = sound_subscription(rows, subscription_id)
    if record is None:
        return ()
    subscription = record.subscription
    if subscription.request_flags is not None:
        return (subscription.request_flags,)
    return _of_run(rows, subscription.registered_by_run_id)


def _work(rows: RowReader, work_item_id: WorkItemId) -> _Sources:
    """The latest work on an item, else the request that asked for it."""

    item = rows.get(WORK_ITEM, str(work_item_id))
    request = (
        None
        if item is None or item.delegation is None
        else rows.get(MESSAGE, str(item.delegation.request_message_id))
    )
    for record in _newest_code_runs(rows):
        if work_item_id in record.work_item_ids:
            return _code(rows, record.code_run_id)
        if request is not None and record.submitted_at < request.occurred_at:
            break
    return () if request is None else _message(rows, request)


def _newest_code_runs(rows: RowReader) -> Iterator[CodeRunRecord]:
    before: int | None = None
    while page := rows.page(
        CODE_RUN_RECORD, RowPage(before=before, limit=_WALK, newest_first=True)
    ):
        yield from (record for _number, record in page)
        before = page[-1][0]


def _delegation_asked_by(rows: RowReader, message_id: MessageId) -> MessageId | None:
    """The delegation whose request this message is, told without reading it."""

    return next(
        (
            MessageId(key)
            for _number, (key,) in rows.keys(DELEGATION, "request", str(message_id))
        ),
        None,
    )


def _author_sources(rows: RowReader, message_id: MessageId) -> _Sources:
    """The request authority of one of this Agent's messages."""

    posted = rows.get(MESSAGE, str(message_id))
    if posted is not None:
        if posted.sender_endpoint_id != context_endpoint_id(
            context_of(rows).context_id
        ):
            return ()
        if posted.code_run_id is not None:
            return _code(rows, CodeRunId(posted.code_run_id))
        if isinstance(posted.content, InteractionRequestContent):
            return _of_run(rows, posted.content.run_id)
        return _of_run(rows, None if posted.origin is None else posted.origin.run_id)
    if (delegation_id := _delegation_asked_by(rows, message_id)) is not None:
        return _delegated(rows, delegation_id)
    # The receiver alone keeps a message sent to an Agent below; the call that
    # sent it names it in its result.
    return next(
        (
            sources
            for operation in reversed(rows.where(OPERATION, "sent", str(message_id)))
            if (sources := _call(rows, operation))
        ),
        (),
    )


def _posted_here(rows: RowReader, message_id: MessageId) -> _Sources:
    sources = _author_sources(rows, message_id)
    posted = rows.get(MESSAGE, str(message_id))
    if posted is not None and posted.code_run_id is not None:
        record = rows.get(CODE_RUN_RECORD, str(posted.code_run_id))
        if record is not None and record.limit is not None:
            return (*(sources or (_OWN,)), record.limit.flags)
    return sources


def _handle(rows: RowReader, entry: InboxEntry) -> _Sources:
    ready = decode_handle_ready(entry.body, schema_version=entry.schema_version)
    return _call(rows, rows.get(OPERATION, str(ready.operation_id)))


def _named(body: JsonValue, field: str) -> str | None:
    value = body.get(field) if isinstance(body, dict) else None
    return None if value is None else str(value)


def _call_named_by(rows: RowReader, entry: InboxEntry) -> _Sources:
    """A call's end, or a Plugin's Message: the call it names, if it names one."""

    named = _named(entry.body, "operation_id")
    operation = None if named is None else rows.get(OPERATION, named)
    send = send_of(operation)
    if send is not None:
        return _posted_here(rows, send.message_id)
    return _call(rows, operation)


def _run_named_by(rows: RowReader, entry: InboxEntry) -> _Sources:
    return _of_run(rows, _named(entry.body, "run_id"))


def _context_full(rows: RowReader, entry: InboxEntry) -> _Sources:
    full = InferenceContextFull.model_validate(entry.body)
    return _inference(rows, full.inference_origin.operation_id)


def _idle(rows: RowReader, entry: InboxEntry) -> _Sources:
    reminder = WorkIdleReminded.model_validate(entry.body)
    return (
        _of_run(rows, reminder.after_run_id)
        if reminder.after_inference_id is None
        else _inference(rows, reminder.after_inference_id)
    )


def _unreadable(rows: RowReader, entry: InboxEntry) -> _Sources:
    """What the lost input was allowed, by its Message; the least without one."""

    lost = str(InputUnreadable.model_validate(entry.body).input_id)
    number = rows.number(INPUT, lost)
    sent = None if number is None else rows.found_by(INPUT, number, "source")
    try:
        posted = rows.get(MESSAGE, sent or lost)
        named = () if posted is None else _message(rows, posted)
    except StoredRowInvalid:
        named = ()
    return named or (_NARROWEST,)


def _delegated(rows: RowReader, delegation_id: MessageId) -> _Sources:
    delegation = rows.get(DELEGATION, str(delegation_id))
    return () if delegation is None else _code(rows, delegation.code_run_id)


# What tells an Agent of work it delegated, by the delegation it names.
_DELEGATION_FACTS: Mapping[
    MessageName,
    type[DelegationSettled | DelegationOwnerLost | DelegationOwnerStopped],
] = {
    DELEGATION_SETTLED: DelegationSettled,
    DELEGATION_OWNER_LOST: DelegationOwnerLost,
    DELEGATION_OWNER_STOPPED: DelegationOwnerStopped,
}


def _delegation_of(rows: RowReader, entry: InboxEntry) -> MessageId | None:
    """The delegation an input takes its flags from, if it is of one."""

    if (fact := _DELEGATION_FACTS.get(entry.name)) is not None:
        return fact.model_validate(entry.body).delegation_id
    if entry.channel_id is None:
        return None
    posted = rows.get(MESSAGE, str(entry.source_message_id))
    return None if posted is None else _delegation_answered(rows, posted)


def _delegation_answered(
    rows: RowReader, message: PostedCommunicationMessage
) -> MessageId | None:
    """The delegation whose request a message answers."""

    if message.reply_to is None or rows.get(MESSAGE, str(message.reply_to)) is not None:
        return None
    return _delegation_asked_by(rows, message.reply_to)


def _damaged(
    rows: RowReader, delegation_id: MessageId | None
) -> StoredRowInvalid | None:
    if delegation_id is None:
        return None
    try:
        rows.get(DELEGATION, str(delegation_id))
    except StoredRowInvalid as damage:
        return damage
    return None


def refusing_damage(rows: RowReader, entry: InboxEntry) -> StoredRowInvalid | None:
    """The damaged delegation or Inference an input belongs to, which refuses it.

    Nothing else says which request the work was for, so the input could run
    with more permissions than that request had. It waits unclaimed until the
    row reads again, and every other input is answered meanwhile. One that names
    no work waits only for the next Inference: see `waits_for_new_work`.
    """

    damage = _damaged(rows, _delegation_of(rows, entry))
    if damage is not None:
        return damage
    try:
        _sources(rows, entry.message_id)
    except StoredRowInvalid as found:
        # Any other damage is met, and named, where that row is needed.
        return found if found.kind == INFERENCE.name else None
    return None


def waits_for_new_work(rows: RowReader, entry: InboxEntry) -> bool:
    """Whether a refused input goes on once a new message started an Inference."""

    try:
        return not _input_sources(rows, entry.message_id)
    except StoredRowInvalid:
        return False


def refused_inputs(
    rows: RowReader,
) -> tuple[tuple[InboxEntry, StoredRowInvalid], ...]:
    """Every waiting input that is refused, with the damage that refuses it."""

    return tuple(
        (entry, damage)
        for entry in sound_inputs(rows, "unclaimed")
        if (damage := refusing_damage(rows, entry)) is not None
    )


# Where each input that is no message takes its flags. None states that the
# fact belongs to no work: it is read like an input that names no source.
INPUT_FLAGS: Mapping[MessageName, Callable[[RowReader, InboxEntry], _Sources] | None]
INPUT_FLAGS = {
    CONTEXT_METADATA_CHANGED: lambda _rows, _entry: (_OWN,),
    CODE_RUN_SETTLED: lambda rows, entry: _code(
        rows, CodeRunSettled.model_validate(entry.body).code_run_id
    ),
    CODE_RUN_STILL_RUNNING: lambda rows, entry: _code(
        rows, CodeRunStillRunning.model_validate(entry.body).code_run_id
    ),
    INFERENCE_CONTEXT_FULL: _context_full,
    WORK_IDLE_REMINDED: _idle,
    INPUT_UNREADABLE: _unreadable,
    WORK_CANCEL_REQUESTED: lambda rows, entry: _work(
        rows, WorkCancelRequested.model_validate(entry.body).work_item_id
    ),
    **dict.fromkeys(
        _DELEGATION_FACTS,
        lambda rows, entry: _delegated(
            rows,
            _DELEGATION_FACTS[entry.name].model_validate(entry.body).delegation_id,
        ),
    ),
    EVENT_FIRED: lambda rows, entry: _subscription(
        rows, EventFired.model_validate(entry.body).subscription_id
    ),
    EVENT_TIMER_MISSED: lambda rows, entry: _subscription(
        rows, EventTimerMissed.model_validate(entry.body).subscription_id
    ),
    **dict.fromkeys(CALL_END_MESSAGE_NAMES, _call_named_by),
    CONTEXT_RESULT_DELIVERED: _call_named_by,
    AGENT_NOT_CREATED: _call_named_by,
    # The health of a connection or of the file watch, which many requests use.
    **dict.fromkeys(SOURCE_FAILURE_MESSAGE_NAMES),
}

# Inputs of releases that ran the model in Runs and Steps. No Agent is given one.
_RELEASED_INPUT_FLAGS = {
    HANDLE_READY: _handle,
    parse_message_name("run.skill_activated"): _run_named_by,
    parse_message_name("run.skill_deactivated"): _run_named_by,
    parse_message_name("step.report"): _run_named_by,
}

# Every Message an Agent can be given. A received one reads as a posted one.
AGENT_INPUT_NAMES = frozenset({MESSAGE_POSTED, *INPUT_FLAGS})


__all__ = [
    "AGENT_INPUT_NAMES",
    "ARRIVING",
    "Arriving",
    "arriving_flags",
    "carried_flags",
    "code_call_flags",
    "code_run_flags",
    "limit_beside_running_code",
    "posted_flags",
    "refused_inputs",
    "refusing_damage",
    "submitted_flags",
    "waits_for_new_work",
]
