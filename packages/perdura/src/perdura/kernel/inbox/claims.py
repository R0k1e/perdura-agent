"""Receive an input, claim it once, and end it when its consumer has.

An input is one row. It is asked for in a fixed order: by code that awaits it,
then by a subscription, then by the router, then by the Inference it wakes.
Whoever is first writes itself on the row, in the transaction that made it the
consumer, and nobody claims a row that has a claim.

A claim is given back only by code that never read what it claimed. An input
stays live until its consumer has ended:

- code that awaited it, once the awaiting call has ended and the CodeRun it
  ran in has settled;
- a subscription or the router took it for good, but the next turn of the
  model is told who did, so it ends with a turn that ended after it arrived;
- an Inference, once it and its CodeRuns have ended. One that failed or paused
  keeps its inputs until the Inference that goes on with them has ended.

An input nobody claimed ends in the transaction that makes it old news: a
reminder when its code settles, and what code of replaced instructions reported.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.abi.notice.message import Message
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOperationSummary,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
    InferencePhase,
)
from perdura.kernel.context.conversation_projection import awaited_message_id
from perdura.kernel.context.delegation import (
    AWAIT_WORK_COMPLETION,
    DELEGATION_SETTLED,
    DelegationSettled,
)
from perdura.kernel.context.lost_inferences import inference_phase
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.open_code import open_code_runs
from perdura.kernel.context.operation_source import only_waits
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    GOAL_REVISION,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
    ContextTransaction,
    active_inference,
    context_of,
)
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.frame import inbox_frame
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.request_source import InputFact, RequestSource
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OperationId,
    SchemaVersion,
)

_OPEN_PHASES = frozenset({OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING})


def find_input(rows: RowReader, message_id: MessageId) -> InboxEntry | None:
    """The input an Inference answers, by its own id or the id it was sent under.

    A Message from another Agent's store keeps the id it has there as the
    input; its row has the id it was received under.
    """

    held = rows.get(INPUT, str(message_id))
    if held is not None:
        return held
    sent = rows.where(INPUT, "source", str(message_id))
    return sent[-1] if sent else None


def sound_input(rows: RowReader, message_id: MessageId) -> InboxEntry | None:
    """The input `find_input` gives; None also when it is damaged.

    For a reader that says less without it.
    """

    try:
        return find_input(rows, message_id)
    except StoredRowInvalid:
        return None


def input_message(rows: RowReader, entry: InboxEntry) -> PostedCommunicationMessage:
    """The Message of a Channel this input stands for, held here or copied here."""

    message = rows.get(MESSAGE, str(entry.source_message_id))
    if message is None:
        raise LookupError(
            f"An input has no Message; source_message_id={entry.source_message_id!r}"
        )
    return message


def is_opening_input(rows: RowReader, message_id: MessageId) -> bool:
    """Whether this Message opened the Context: its first Inference's input.

    The opening has no Inbox row; the Context's instructions are what the first
    Inference answers.
    """

    context = context_of(rows)
    return (
        message_id in {context.creation_message_id, context.opened_message_id}
        and rows.number(INPUT, str(message_id)) is None
    )


def receive_input(
    tx: ContextTransaction,
    message: Message,
    *,
    position: LogPosition,
    schema_version: SchemaVersion,
    goes_on_from: RequestSource,
    channel_id: ChannelId | None = None,
    sent_from: tuple[ContextId, MessageId] | None = None,
) -> None:
    """Record a fact of this Context as an input; code that awaits it takes it.

    A copy of another Context's Message names that Context and its id there.
    """

    message_id = message.meta.id
    if tx.number(INPUT, str(message_id)) is not None:
        raise ValueError(f"Inbox input already exists: {message_id}")
    source_context_id, source_message_id = sent_from or (
        tx.context.context_id,
        message_id,
    )
    entry = InboxEntry(
        message_id=message_id,
        source_context_id=source_context_id,
        source_message_id=source_message_id,
        channel_id=channel_id,
        position=position,
        frame=inbox_frame(message, schema_version),
        goes_on_from=goes_on_from,
    )
    tx.put(entry)
    _offer_to_code(tx, entry)


def receive_own_fact(tx: ContextTransaction, fact: InputFact) -> None:
    """Record the fact the Command appended last as an input of this Context."""

    message = tx.facts[-1]
    if message.data != fact:
        raise ValueError(f"The last fact is another one; name={message.meta.name}")
    receive_input(
        tx,
        message,
        position=tx.position,
        schema_version=context_message_version(message.meta.name),
        goes_on_from=fact.goes_on_from,
    )


def take_past_agent(
    tx: ContextTransaction, entry: InboxEntry, taken_by: InputClaim
) -> None:
    """End an input that something else acts on; the next turn tells who took it."""

    open_turn = active_inference(tx)
    untold = tx.get(MESSAGE, str(entry.source_message_id)) is not None
    tx.put(
        entry.model_copy(
            update={
                "claimed_by": taken_by,
                "ended": True,
                "untold": untold,
                "taken_during": open_turn.origin.operation_id
                if untold and open_turn is not None
                else None,
            }
        )
    )


def end_untold(tx: ContextTransaction, turn: OperationId) -> None:
    """A turn told the Agent who took the inputs its prompt named."""

    tx.put(
        *(
            entry.model_copy(update={"untold": False, "taken_during": None})
            for taker in tx.counts(INPUT, "untold")
            for entry in sound_inputs(tx, "untold", taker)
            if entry.taken_during != turn
        )
    )


def take_awaited_input(tx: ContextTransaction, wait: NativeOperationRecord) -> None:
    """Give a wait that just began the input that already ends it."""

    if not awaits_now(tx, wait):
        return
    for entry in sound_inputs(tx, "unclaimed"):
        if open_to_code(tx, entry) and _ends_wait(tx, entry, wait):
            tx.put(entry.model_copy(update={"claimed_by": _code_claim(wait)}))
            return


def release_answer(tx: ContextTransaction, wait: NativeOperationRecord) -> None:
    """Give back what a wait took and never returned.

    An answer to the approval of a call was for that call alone. A wait lost
    with its process keeps its answer until the CodeRun settles, so its caller
    does not ask this.
    """

    if only_waits(wait):
        release_inputs(
            tx,
            tuple(
                entry.message_id
                for entry in sound_inputs(tx, "claimed_by", str(wait.operation_id))
            ),
        )


def release_inputs(tx: ContextTransaction, message_ids: tuple[MessageId, ...]) -> None:
    """Give inputs back, to other code that awaits them or else to the model."""

    released = [
        entry.model_copy(update={"claimed_by": None})
        for message_id in message_ids
        if (entry := tx.get(INPUT, str(message_id))) is not None and not entry.ended
    ]
    tx.put(*released)
    for entry in released:
        _offer_to_code(tx, entry)


def consume_returned_input(
    tx: ContextTransaction, wait: NativeOperationRecord, source_message_id: MessageId
) -> None:
    """Make the call that returned an input first its consumer.

    Several waits can end with one card's answer or one WorkItem's end. The
    input stays with the first to return it.
    """

    for entry in tx.where(INPUT, "source", str(source_message_id)):
        claim = entry.claimed_by
        if claim is None or claim.kind is not InputClaimKind.CODE or entry.ended:
            continue
        holder = tx.get(OPERATION, claim.consumer_id)
        if holder is not None and awaits_now(tx, holder):
            tx.put(entry.model_copy(update={"claimed_by": _code_claim(wait)}))


def claimed_answer(
    rows: RowReader, operation_id: OperationId
) -> PostedCommunicationMessage | None:
    """The message a wait is recorded as the consumer of."""

    for entry in sound_inputs(rows, "claimed_by", str(operation_id)):
        if entry.channel_id is not None:
            return rows.get(MESSAGE, str(entry.source_message_id))
    return None


def end_inputs(tx: ContextTransaction) -> None:
    """End every live input whose consumer can no longer act on it."""

    for entry in sound_inputs(tx, "live"):
        claim = entry.claimed_by
        if claim is None:
            continue
        if claim.kind is InputClaimKind.CODE:
            ended = _code_ended(tx, claim.consumer_id)
        elif claim.kind is InputClaimKind.INFERENCE:
            ended = _inference_ended(tx, claim.consumer_id)
        else:
            raise ValueError(
                "An input nothing here still acts on was ended when it was taken; "
                f"message_id={entry.message_id!r}"
            )
        if ended:
            tx.put(entry.model_copy(update={"ended": True}))


def end_old_news(tx: ContextTransaction, is_old: Callable[[InboxEntry], bool]) -> None:
    """End each input nobody took that says nothing new after this commit."""

    tx.put(
        *(
            entry.model_copy(update={"ended": True})
            for entry in sound_inputs(tx, "unclaimed")
            if is_old(entry)
        )
    )


def calling_code(
    rows: RowReader, operation: NativeOperationRecord
) -> CodeRunClaim | None:
    """The claim a call of code still acts for: its running one, or its ended one.

    The end of the code ends only its waiting. A call that waits for an
    approval, or runs on one, is durable: it stays the call of the claim that
    made it, until its Context is closed, paused or cancelled, or works under
    other instructions. Code the Host lost while an effect of it may have run
    leaves none of its calls open. What a call started of its own, such as the
    process it stands for, acts for the same claim on the same approval.
    """

    origin, context = operation.origin, context_of(rows)
    if not isinstance(origin, CodeRunOperationOrigin) or operation.run_id is not None:
        return None
    claim = rows.get(CODE_RUN_CLAIM, str(origin.claim_message_id))
    if claim is None:
        starter = operation.host_handle_source_operation_id
        asked = None if starter is None else rows.get(OPERATION, str(starter))
        claim = _claim_of_ended_code(
            rows, asked or operation, str(origin.claim_message_id)
        )
    if (
        claim is None
        or operation.phase not in _OPEN_PHASES
        or context.lifecycle is not ContextLifecycle.OPEN
        or context.opened_message_id is None
        or context.paused
        or claim.context_id != context.context_id
        or claim.goal_revision != goal_revision(rows)
        or ended_by_cancel(context, claim)
    ):
        return None
    return claim


def code_of_call(rows: RowReader, operation_id: OperationId) -> CodeRunRecord | None:
    """The record of the code one call acts for, if it acts for code."""

    operation = rows.get(OPERATION, str(operation_id))
    claim = None if operation is None else calling_code(rows, operation)
    return None if claim is None else rows.get(CODE_RUN_RECORD, str(claim.code_run_id))


def ended_by_cancel(context: ContextMetadata, claim: CodeRunClaim) -> bool:
    """Whether a person cancelled the Context's work after this code was taken.

    It ends the code and with it every call that has not started, also one the
    code asks for before its process hears of the cancel.
    """

    return context.last_cancel_revision > claim.control_revision


def goal_revision(rows: RowReader) -> int:
    """How often the Context's instructions were replaced."""

    revision = rows.get(GOAL_REVISION, "singleton")
    return 0 if revision is None else revision.value


def settlement_wakes(
    tx: ContextTransaction,
    submission: CodeRunSubmission,
    settled: CodeRunSettlement,
    *,
    claimed_inline: bool,
    progress_limited: bool,
) -> bool:
    """Whether this settlement becomes an input of the model.

    Code of an earlier goal reports nothing: its instructions were replaced.
    """

    return settled.claim.goal_revision == goal_revision(tx) and _is_reported(
        submission,
        claimed_inline=claimed_inline,
        outcome=settled.outcome,
        operations=settled.operations,
        progress_limited=progress_limited,
    )


_FAILED_OUTCOMES = frozenset({CodeRunOutcome.FAILED, CodeRunOutcome.INTERRUPTED})


def _is_reported(
    submission: CodeRunSubmission,
    *,
    claimed_inline: bool,
    outcome: CodeRunOutcome,
    operations: tuple[CodeRunOperationSummary, ...],
    progress_limited: bool,
) -> bool:
    """Whether one CodeRun settlement is an Inbox input for the model.

    A settlement the submitting inference received inline was consumed
    there, a judgment included. Otherwise a judgment wakes once. Maintenance
    code reports only to its own inference. Otherwise
    the submitter's `notify` decides, with its default chosen by origin: a
    model-submitted CodeRun reports every result, a subscription's reports
    only failures, unknown outcomes and calls that ended with it. A model chain
    that stopped making progress is not woken by its own settlements again.
    """

    if claimed_inline:
        return False
    if outcome is CodeRunOutcome.NEEDS_DECISION:
        return True
    if progress_limited and submission.origin is CodeRunOrigin.SUBSCRIPTION:
        return True
    return _submitter_hears(
        submission,
        progress_limited=progress_limited,
        went_wrong=outcome in _FAILED_OUTCOMES
        or any(
            (
                operation.certainty is OperationOutcomeCertainty.MAY_HAVE_RUN
                # Somebody asked for that end, so it went as it should.
                and operation.outcome is not OperationOutcome.CANCELLED
            )
            or operation.ended_with_its_code
            for operation in operations
        ),
    )


def call_end_wakes(
    rows: RowReader, operation: NativeOperationRecord, origin: CodeRunOperationOrigin
) -> bool:
    """Whether the end of a call that outlived its code becomes an input.

    It does under the rule for the settlement of that code. A person who
    cancelled the Context's work must not start work with it.
    """

    for record in rows.where(CODE_RUN_RECORD, "claim", str(origin.claim_message_id)):
        settled = rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))
        submission = rows.sound_row(CODE_RUN, str(record.code_run_id))
        if settled is None or submission is None:
            break
        return (
            settled.claim.goal_revision == goal_revision(rows)
            and not ended_by_cancel(context_of(rows), settled.claim)
            and _submitter_hears(
                submission,
                progress_limited=settled.progress_limited,
                went_wrong=operation.outcome is not OperationOutcome.SUCCEEDED,
            )
        )
    # Nothing says that the Agent asked to be quiet about this code.
    return True


def _submitter_hears(
    submission: CodeRunSubmission, *, progress_limited: bool, went_wrong: bool
) -> bool:
    """Whether whoever submitted code asked to hear of what it led to."""

    if submission.origin is CodeRunOrigin.MAINTENANCE:
        return False
    if progress_limited and submission.origin is not CodeRunOrigin.SUBSCRIPTION:
        return False
    notify = submission.effective_notify
    return notify is CodeRunNotify.ALWAYS or (
        notify is CodeRunNotify.ON_FAILURE and went_wrong
    )


def awaits_now(tx: ContextTransaction, operation: NativeOperationRecord) -> bool:
    """Whether live code of the current goal still waits in this call.

    A call that outlived its code waits on for its approval by itself.
    """

    origin = operation.origin
    if not isinstance(origin, CodeRunOperationOrigin):
        return False
    running = tx.get(CODE_RUN_CLAIM, str(origin.claim_message_id))
    if running is None:
        return calling_code(tx, operation) is not None
    return (
        running.goal_revision == goal_revision(tx) and operation.phase in _OPEN_PHASES
    )


def _claim_of_ended_code(
    rows: RowReader, operation: NativeOperationRecord, claim_id: str
) -> CodeRunClaim | None:
    authorization = operation.authorization
    if (
        authorization is None
        or authorization.goal_epoch != context_of(rows).permission_goal_epoch
    ):
        return None
    ended = settlement_of(rows, claim_id)
    if ended is None or (
        ended.outcome is CodeRunOutcome.INTERRUPTED
        and any(
            _may_have_run(rows, call) and call.name not in WAIT_ONLY_SYSCALLS
            for call in ended.operations
        )
    ):
        return None
    return ended.claim


def _may_have_run(rows: RowReader, call: CodeRunOperationSummary) -> bool:
    """Whether a call of ended code is uncertain by now.

    Work that ran on when its code ended may have been lost since.
    """

    certainty = call.certainty
    if certainty is OperationOutcomeCertainty.RUNNING:
        now = rows.get(OPERATION, str(call.operation_id))
        certainty = certainty if now is None else now.certainty
    return certainty is OperationOutcomeCertainty.MAY_HAVE_RUN


def settlement_of(rows: RowReader, claim_id: str) -> CodeRunSettlement | None:
    """How the code of one claim ended, None while it has not."""

    for record in rows.where(CODE_RUN_RECORD, "claim", claim_id):
        return rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))
    return None


def _offer_to_code(tx: ContextTransaction, entry: InboxEntry) -> None:
    """Give one input to the first live wait it ends, if there is one."""

    if not open_to_code(tx, entry):
        return
    for wait in tx.where(OPERATION, *OPERATION.unfinished):
        if (
            _ends_wait(tx, entry, wait)
            and awaits_now(tx, wait)
            # One call may wait for the answers to several approvals.
            and (
                awaited_message_id(wait) is None
                or claimed_answer(tx, wait.operation_id) is None
            )
        ):
            tx.put(entry.model_copy(update={"claimed_by": _code_claim(wait)}))
            return


def open_to_code(rows: RowReader, entry: InboxEntry) -> bool:
    """Whether awaiting code may still take this input.

    An Inference opened for a message answers it, so the message stays its own.
    """

    if entry.claimed_by is not None:
        return False
    return not any(
        admission.communication_origin is not None
        and admission.communication_origin.channel_id == entry.channel_id
        and admission.communication_origin.source_context_id == entry.source_context_id
        for admission in rows.sound_where(
            INFERENCE, "conversation", str(entry.source_message_id)
        )
    )


def _ends_wait(
    tx: ContextTransaction, entry: InboxEntry, wait: NativeOperationRecord
) -> bool:
    """Whether this input is what the call waits for."""

    if wait.request.name == AWAIT_WORK_COMPLETION:
        arguments = wait.request.arguments
        if entry.name != DELEGATION_SETTLED or not isinstance(arguments, dict):
            return False
        settled = DelegationSettled.model_validate(entry.body)
        return (
            arguments.get("context_id") == settled.receiver_context_id
            and arguments.get("work_item_id") == settled.work_item_id
        )
    if wait.request.name == OperationOperation.RESULT_READ.value and (
        entry.name in CALL_END_MESSAGE_NAMES
    ):
        return _call_ended_by(entry) == _read_call(wait)
    anchor = awaited_message_id(wait)
    if entry.channel_id is None:
        return False
    reply = tx.get(MESSAGE, str(entry.source_message_id))
    if reply is None:
        raise ValueError(f"The Message of an input is absent: {entry.message_id}")
    if _answers_card_in_flight(tx, reply, wait):
        return True
    if wait.authorization is not None:
        return reply.reply_to in wait.authorization.request_message_ids and isinstance(
            reply.content, InteractionResponseContent
        )
    if (
        anchor is None
        or reply.reply_to != anchor
        or reply.sender_endpoint_id == context_endpoint_id(tx.context.context_id)
    ):
        return False
    request = tx.get(MESSAGE, str(anchor))
    if request is None:
        # A message sent to an Agent below is held by its receiver only; its
        # reply reaches this Agent as a received message that answers it.
        return isinstance(reply.content, TextMessageContent)
    if entry.channel_id != request.channel_id:
        return False
    # A text answers a message; an interaction response answers a card.
    if isinstance(request.content, InteractionRequestContent):
        return isinstance(reply.content, InteractionResponseContent)
    return isinstance(reply.content, TextMessageContent)


def _answers_card_in_flight(
    tx: ContextTransaction,
    reply: PostedCommunicationMessage,
    wait: NativeOperationRecord,
) -> bool:
    """Whether this answers a card of the call itself, or of the call it reads.

    A call in flight has no authorization note: its card names it instead.
    """

    if reply.reply_to is None or not isinstance(
        reply.content, InteractionResponseContent
    ):
        return False
    card = tx.get(MESSAGE, str(reply.reply_to))
    if card is None or not isinstance(card.content, InteractionRequestContent):
        return False
    called = (
        _read_call(wait)
        if wait.request.name == OperationOperation.RESULT_READ.value
        else wait.operation_id
    )
    return called is not None and card.content.in_flight_operation_id == called


def _read_call(read: NativeOperationRecord) -> object:
    """The call whose result this call reads."""

    arguments = read.request.arguments
    return arguments.get("operation_id") if isinstance(arguments, dict) else None


def _call_ended_by(entry: InboxEntry) -> object:
    return entry.body.get("operation_id") if isinstance(entry.body, dict) else None


def end_told_of(rows: RowReader, read: NativeOperationRecord) -> InboxEntry | None:
    """The live input that says how the call ended whose result this call read."""

    called = _read_call(read)
    return next(
        (
            entry
            for entry in sound_inputs(rows, "live")
            if entry.name in CALL_END_MESSAGE_NAMES and _call_ended_by(entry) == called
        ),
        None,
    )


def _code_claim(wait: NativeOperationRecord) -> InputClaim:
    return InputClaim(kind=InputClaimKind.CODE, consumer_id=str(wait.operation_id))


def _code_ended(tx: ContextTransaction, operation_id: str) -> bool:
    operation = tx.get(OPERATION, operation_id)
    if (
        operation is None
        or operation.phase is not OperationPhase.SETTLED
        or operation.outcome is None
    ):
        return False
    origin = operation.origin
    return not (
        isinstance(origin, CodeRunOperationOrigin)
        and tx.get(CODE_RUN_CLAIM, str(origin.claim_message_id)) is not None
    )


def _inference_ended(tx: ContextTransaction, inference_id: str) -> bool:
    phase = inference_phase(tx, inference_id)
    if phase is None or phase is InferencePhase.QUEUED:
        return False
    if phase.unanswered:
        later = tx.keys(INFERENCE, "continues", inference_id)
        if not later or not all(_inference_ended(tx, key) for _number, (key,) in later):
            return False
    return all(
        code.inference_origin is None
        or str(code.inference_origin.operation_id) != inference_id
        for code in open_code_runs(tx)
    )


__all__ = [
    "awaits_now",
    "call_end_wakes",
    "calling_code",
    "claimed_answer",
    "code_of_call",
    "consume_returned_input",
    "end_inputs",
    "end_old_news",
    "end_told_of",
    "end_untold",
    "ended_by_cancel",
    "goal_revision",
    "receive_input",
    "receive_own_fact",
    "release_answer",
    "release_inputs",
    "settlement_of",
    "settlement_wakes",
    "take_awaited_input",
    "take_past_agent",
]
