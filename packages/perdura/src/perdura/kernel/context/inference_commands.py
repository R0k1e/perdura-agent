"""The Commands that run an Inference and the code it submitted.

An Inference is one row that ends once; each model request it made is another.
Ending it consumes its inputs, publishes or discards the revision a
Maintenance staged, and says what an Inference that ran full hands on.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import MessageSource
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.tool.object_reference import OBJECT_GET
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    CLAIM_CODE_RUN,
    END_FULL_INFERENCE,
    END_INFERENCE,
    INFERENCE_ENDED,
    INFERENCE_REQUEST_RECORDED,
    RECORD_INFERENCE_REQUEST,
    REMIND_CODE_RUN,
    CancelCodeRun,
    ClaimCodeRun,
    EndFullInference,
    EndInference,
    InferenceEnded,
    InferenceRequestRecorded,
    RecordInferenceRequest,
    RemindCodeRun,
)
from perdura.kernel.context.code_run_shown import shown_entries
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    FAILED_REQUEST_FINISH_REASON,
    INFERENCE_CONTEXT_FULL,
    INFERENCE_NOTE_CHARS,
    INFERENCE_NOTE_LIMIT,
    CodeRunId,
    CodeRunOutcome,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceContextFull,
    InferenceLifecycle,
    InferenceNote,
    InferencePhase,
    InferenceTurnRecord,
    RequestFinish,
)
from perdura.kernel.context.commands import ContextCommandRefused, PromptOutdated
from perdura.kernel.context.context_editing import (
    MAINTENANCE_REQUESTED,
    REQUEST_MAINTENANCE,
    RequestMaintenance,
)
from perdura.kernel.context.context_sections import (
    BUDGET_REASON_PREFIX,
    MAINTENANCE_REASON_CHARS,
    ContextEntry,
    MaintenanceRequest,
)
from perdura.kernel.context.context_tail import THOUGHT_KIND, fact_entry_id
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    TERMINATE_INFERENCE,
    InferenceTerminated,
    TerminateInference,
)
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    RECORD_INFERENCE_PROMPT,
    InferencePromptPurpose,
    RecordInferencePrompt,
)
from perdura.kernel.context.lost_inferences import (
    held_inputs,
    inference_to_release,
    was_answered,
)
from perdura.kernel.context.maintenance_effect import measure_maintenance
from perdura.kernel.context.open_code import open_code_run
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    INPUT,
    MESSAGE,
    NOTE,
    OPERATION,
    TURN,
    WORK_ITEM,
    ContextTransaction,
    active_inference,
    context_of,
    latest,
)
from perdura.kernel.context.section_rows import (
    append_to_tail,
    close_maintenance,
    read_sections,
    request_maintenance,
    sections_head,
)
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.execution.models import StepProgress, text_sha256
from perdura.kernel.inbox.claims import (
    end_inputs,
    end_untold,
    goal_revision,
    receive_own_fact,
    sound_input,
)
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowKind, RowPage, RowReader
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)
from pydantic import BaseModel, JsonValue

# How many of a chain's newest verdicts say whether an observation is a repeat.
# A chain that never changes state is unbounded; a repeat is looked for here.
PROGRESS_WINDOW = 64

CODE_RUN_CLAIMED = parse_message_name("code_run.claimed")
CODE_RUN_CANCEL_REQUESTED = parse_message_name("code_run.cancel_requested")


def require_open_inference(
    tx: ContextTransaction, origin: ContextInferenceOrigin
) -> InferenceAdmission:
    """The exact Inference a result names, which must still be open.

    One whose row is damaged is lost: its result is refused, and what it took
    goes to the next one.
    """

    admission = tx.sound_row(INFERENCE, str(origin.operation_id))
    if (
        admission is None
        or admission.lifecycle is None
        or admission.lifecycle.phase is not InferencePhase.QUEUED
        or admission.origin != origin
        or admission.goal_revision != goal_revision(tx)
    ):
        raise ContextCommandRefused(
            "Inference result requires its exact queued admission and input"
        )
    return admission


def end_lifecycle(
    tx: ContextTransaction,
    admission: InferenceAdmission,
    phase: InferencePhase,
    *,
    fact_id: MessageId,
    at: OccurredAt,
    failure: InferenceTerminated | None = None,
) -> None:
    """End an Inference, with the Maintenance revision and the inputs it held."""

    tx.put(
        admission.model_copy(
            update={
                "lifecycle": InferenceLifecycle(
                    phase=phase,
                    terminal_message_id=fact_id,
                    settled_at=at,
                    failure=None if failure is None else failure.failure,
                )
            }
        )
    )
    if not admission.maintenance:
        for turn in tx.where(TURN, "inference", str(admission.origin.operation_id)):
            if turn.code_run_id is None:
                continue
            settlement = tx.get(CODE_RUN_SETTLEMENT, str(turn.code_run_id))
            if settlement is not None and settlement.claimed_inline:
                for entry in shown_entries(tx, settlement):
                    append_to_tail(tx, entry)
    close_maintenance(tx, admission.origin.operation_id, phase)
    end_inputs(tx)
    if not admission.maintenance and not phase.unanswered:
        end_untold(tx, admission.origin.operation_id)


def end_inference(tx: ContextTransaction, data: EndInference) -> None:
    ended, origin = data.ended, data.ended.inference_origin
    _require_open_context(tx, ended.context_id, "Inference end")
    if origin is None or ended.inference_id != origin.operation_id:
        raise ContextCommandRefused(
            "Inference result requires its exact queued execution and input"
        )
    if ended.goal_revision != goal_revision(tx):
        raise ContextCommandRefused(
            "Inference end requires its current open Context and goal"
        )
    admission = require_open_inference(tx, origin)
    staged = sections_head(tx).maintenance
    if staged is not None and staged.inference_id == origin.operation_id:
        effect = measure_maintenance(read_sections(tx))
        ended = ended.model_copy(update={"maintenance_effect": effect})
        if staged.unshown:
            head = sections_head(tx)
            tx.put(head.model_copy(update={"folded_refs": effect.folded_refs}))
    tx.fact(
        data.message_id,
        INFERENCE_ENDED,
        ended,
        at=data.occurred_at,
        source=data.source,
    )
    completion = ModelCompletion.model_validate(ended.provider_completion)
    _keep_closing_text(tx, admission, ended, completion, at=data.occurred_at)
    put_turn(
        tx,
        admission,
        fact_id=data.message_id,
        at=data.occurred_at,
        turn=ended.inference_turn,
        requested_at=ended.requested_at,
        finished=RequestFinish.of_completion(completion),
    )
    if not admission.maintenance and sections_head(tx).full:
        request_maintenance(
            tx,
            MaintenanceRequest(
                request_id=data.message_id,
                at=data.occurred_at,
                reason=f"{BUDGET_REASON_PREFIX}: the observation window or context budget was exceeded",
                urgent=True,
            ),
        )
    _claim_inputs_read_by_code(tx, origin, ended.requested_at)
    end_lifecycle(
        tx,
        admission,
        InferencePhase.SUCCEEDED,
        fact_id=data.message_id,
        at=data.occurred_at,
    )


def end_full_inference(tx: ContextTransaction, data: EndFullInference) -> None:
    """End an Inference whose context is full; its work goes on after Maintenance."""

    origin = data.inference_origin
    _require_open_context(tx, data.context_id, "A full inference")
    admission = require_open_inference(tx, origin)
    if admission.maintenance:
        raise ContextCommandRefused("Maintenance does not wait for Maintenance")
    full = InferenceContextFull(
        context_id=data.context_id,
        inference_origin=origin,
        input_message_id=work_input(tx, origin.input_message_id),
        conversation_reply_to=data.conversation_reply_to,
        progress_chain=inference_chain(tx, origin),
        progress_limited=data.progress_limited,
        maintenance_request_id=admission.admission_message_id,
        reason=data.reason,
    )
    tx.fact(
        data.message_id,
        INFERENCE_CONTEXT_FULL,
        full,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx, full)
    request_maintenance(
        tx,
        MaintenanceRequest(
            request_id=full.maintenance_request_id,
            reason=f"{BUDGET_REASON_PREFIX}: {full.reason}"[:MAINTENANCE_REASON_CHARS],
            at=data.occurred_at,
            urgent=True,
        ),
    )
    end_lifecycle(
        tx,
        admission,
        InferencePhase.SUCCEEDED,
        fact_id=data.message_id,
        at=data.occurred_at,
    )


def ask_for_maintenance(tx: ContextTransaction, data: RequestMaintenance) -> None:
    """Ask that the Context's next Inference run as Maintenance."""

    if data.request.request_id != data.message_id:
        raise ContextCommandRefused("A Maintenance request is named by its message")
    request_maintenance(tx, data.request)
    tx.fact(
        data.message_id,
        MAINTENANCE_REQUESTED,
        data.request,
        at=data.occurred_at,
        source=data.source,
    )


def record_prompt(tx: ContextTransaction, data: RecordInferencePrompt) -> None:
    """Keep what one model request sent, as evidence that no Command reads."""

    request = data.request
    if request.context_id != tx.context.context_id:
        raise ValueError("A request record belongs to the Context that sent it")
    if (
        request.purpose is not InferencePromptPurpose.NAMING
        and request.inference_id is not None
    ):
        admission = tx.sound_row(INFERENCE, str(request.inference_id))
        if (
            admission is None
            or admission.lifecycle is None
            or admission.lifecycle.phase is not InferencePhase.QUEUED
            or admission.origin.run_id != request.run_id
            or admission.model_id != request.model_id
            or admission.maintenance
            != (request.purpose is InferencePromptPurpose.MAINTENANCE)
        ):
            raise ContextCommandRefused(
                "Model request must name the exact active Inference and admitted model"
            )
    sending = data.sending
    if sending is not None:
        head = sections_head(tx)
        if head.version != sending.through - len(sending.changes):
            raise PromptOutdated("The tail changed before this request was recorded")
        if (
            request.inference_id is not None
            and request.purpose is InferencePromptPurpose.REPLY
            and head.prefix is not None
            and not head.refresh
            and head.prefix.model_copy(update={"told": sending.prefix.told})
            != sending.prefix
        ):
            admitted = tx.get(INFERENCE, str(request.inference_id))
            if admitted is not None:
                tx.put(admitted.model_copy(update={"prefix_changed": True}))
        for change in sending.changes:
            append_to_tail(tx, change)
        current = sections_head(tx)
        if request.purpose is InferencePromptPurpose.MAINTENANCE:
            staged = current.maintenance
            if staged is not None:
                current = current.model_copy(
                    update={
                        "maintenance": staged.model_copy(
                            update={
                                "unshown": sending.unshown,
                                "leaving": sending.leaving,
                                "kept_steps": sending.kept_steps,
                            }
                        )
                    }
                )
        head = current.model_copy(
            update={
                "prefix": sending.prefix,
                "refresh": False,
                "folded_refs": (),
                "folded_media": (),
                "full": data.full,
                "window": sending.window,
                "half_budget": sending.half_budget,
                "blocks": (*head.blocks, sending.block)
                if sending.block
                else head.blocks,
            }
        )
    elif request.turn:
        for change in data.inline:
            for entry in change.entries(sections_head(tx).version):
                append_to_tail(tx, entry)
        head = sections_head(tx)
        if data.inline and head.prefix is not None:
            head = head.model_copy(update={"prefix": head.prefix.after(data.inline)})
        if request.purpose is InferencePromptPurpose.REPLY:
            head = head.model_copy(update={"full": data.full})
        if data.room is not None:
            head = head.model_copy(update={"half_budget": data.room.budget // 2})
    if sending is not None or request.turn:
        if data.room is not None:
            head = head.model_copy(
                update={
                    "sent_chars": data.sent_chars,
                    "input_limit": data.room.input_limit,
                }
            )
        tx.put(head)
    tx.fact(
        data.message_id,
        INFERENCE_PROMPT_RECORDED,
        request,
        at=data.occurred_at,
        source=data.source,
    )


def terminate_inference(tx: ContextTransaction, data: TerminateInference) -> None:
    active = active_inference(tx)
    if data.context_id == tx.context.context_id and data.inference_id == (
        inference_to_release(tx)
    ):
        _release_lost(tx, data)
        return
    if (
        data.context_id != tx.context.context_id
        or active is None
        or active.origin.operation_id != data.inference_id
    ):
        raise ContextCommandRefused(
            "Inference termination must name the active admission"
        )
    stop_inference(
        tx,
        active,
        InferenceTerminated(
            context_id=data.context_id,
            inference_id=data.inference_id,
            phase=data.phase,
            failure=data.failure,
        ),
        fact_id=data.message_id,
        at=data.occurred_at,
        source=data.source,
    )


def _release_lost(tx: ContextTransaction, data: TerminateInference) -> None:
    """End a lost Inference by all but its own row, which cannot be written.

    An input its code answered is ended, and the next Inference takes the rest.
    """

    if data.phase is not InferencePhase.FAILED or data.failure is None:
        raise ContextCommandRefused("A lost Inference ends as failed")
    lost = str(data.inference_id)
    for entry in held_inputs(tx, lost):
        tx.put(
            entry.model_copy(
                update={"ended": True}
                if was_answered(tx, lost, entry)
                else {"claimed_by": None}
            )
        )
    close_maintenance(tx, data.inference_id, data.phase)
    tx.fact(
        data.message_id,
        INFERENCE_TERMINATED,
        InferenceTerminated(
            context_id=data.context_id,
            inference_id=data.inference_id,
            phase=data.phase,
            failure=data.failure,
        ),
        at=data.occurred_at,
        source=data.source,
    )


def stop_inference(
    tx: ContextTransaction,
    active: InferenceAdmission,
    ended: InferenceTerminated,
    *,
    fact_id: MessageId,
    at: OccurredAt,
    source: MessageSource,
) -> None:
    """End the active Inference early, with the model request it had open."""

    if ended.phase not in {
        InferencePhase.FAILED,
        InferencePhase.CANCELLED,
        InferencePhase.PAUSED,
    }:
        raise ContextCommandRefused(
            "Only cancellation, pause and failure use explicit Inference termination"
        )
    if (ended.phase is InferencePhase.FAILED) != (ended.failure is not None):
        raise ContextCommandRefused("Only a failed Inference carries a failure")
    record_open_request(tx, active, at=at, source=source)
    tx.fact(fact_id, INFERENCE_TERMINATED, ended, at=at, source=source)
    end_lifecycle(tx, active, ended.phase, fact_id=fact_id, at=at, failure=ended)


def record_request(tx: ContextTransaction, data: RecordInferenceRequest) -> None:
    """Keep a model request that neither submitted code nor ended its Inference.

    An answer that cannot run did nothing, however it differs from the one
    before, so each one adds to the streak. A failed request says nothing
    about the model's progress.
    """

    request, origin = data.request, data.request.inference_origin
    admission = tx.sound_row(INFERENCE, str(origin.operation_id))
    if request.context_id != tx.context.context_id or admission is None:
        raise ContextCommandRefused("A model request requires its own execution")
    if _has_turn(tx, origin.operation_id, request.inference_turn):
        raise ContextCommandRefused(
            "The command that ended the inference recorded this request"
        )
    if request.problem is not None:
        chain = inference_chain(tx, origin)
        previous = next(iter(chain_progress(tx, chain, limit=1)), None)
        streak = 1 if previous is None else previous.streak + 1
        request = request.model_copy(
            update={
                "progress_chain": chain,
                "progress": StepProgress(
                    observation_digest=text_sha256(request.problem),
                    new_input=False,
                    state_changed=False,
                    streak=streak,
                ),
                "progress_limited": streak >= data.progress_limit,
            }
        )
    _put_request(
        tx,
        admission,
        request,
        fact_id=data.message_id,
        at=data.occurred_at,
        source=data.source,
    )


def claim_code_run(tx: ContextTransaction, data: ClaimCodeRun) -> None:
    """Start one submitted CodeRun; no other claim of it is ever admitted."""

    claim, context = data.claim, tx.context
    submission = open_code_run(tx, claim.code_run_id)
    record = tx.get(CODE_RUN_RECORD, str(claim.code_run_id))
    if claim.claim_id != data.message_id:
        raise ContextCommandRefused("Claim identity must match its committed message")
    if (
        submission is None
        or record is None
        or claim.context_id != context.context_id
        or not (
            context.lifecycle is ContextLifecycle.OPEN
            # A closing Context still claims code to cancel it.
            or (
                context.lifecycle is ContextLifecycle.CLOSING
                and record.cancel_reason is not None
            )
        )
        or tx.where(CODE_RUN_CLAIM, "code_run", str(claim.code_run_id))
        or submission.goal_revision != claim.goal_revision
    ):
        raise ContextCommandRefused("Code claim requires its unclaimed submission")
    tx.put(
        claim,
        record.model_copy(
            update={
                "claim_id": claim.claim_id,
                "started_at": data.occurred_at,
                "limit": claim.limit,
            }
        ),
    )
    tx.fact(
        data.message_id,
        CODE_RUN_CLAIMED,
        claim,
        at=data.occurred_at,
        source=data.source,
    )


def cancel_code_run(tx: ContextTransaction, data: CancelCodeRun) -> None:
    """Ask one unsettled CodeRun to stop; the first reason given stays."""

    asked = data.cancellation
    record = tx.get(CODE_RUN_RECORD, str(asked.code_run_id))
    if (
        asked.context_id != tx.context.context_id
        or record is None
        or record.settled_at is not None
    ):
        raise ContextCommandRefused("Only an unsettled CodeRun can be cancelled")
    if record.cancel_reason is None:
        tx.put(record.model_copy(update={"cancel_reason": asked.reason}))
    tx.fact(
        data.message_id,
        CODE_RUN_CANCEL_REQUESTED,
        asked,
        at=data.occurred_at,
        source=data.source,
    )


def remind_code_run(tx: ContextTransaction, data: RemindCodeRun) -> None:
    """Tell the Agent that its code still runs."""

    reminder = data.reminder
    claim = tx.get(CODE_RUN_CLAIM, str(reminder.claim_id))
    submission = None if claim is None else tx.get(CODE_RUN, str(claim.code_run_id))
    if (
        reminder.context_id != tx.context.context_id
        or claim is None
        or submission is None
        or submission.code_run_id != reminder.code_run_id
        or not reminder.applies_to(submission)
    ):
        raise ContextCommandRefused("A progress reminder requires its running CodeRun")
    tx.fact(
        data.message_id,
        CODE_RUN_STILL_RUNNING,
        reminder,
        at=data.occurred_at,
        source=data.source,
    )
    if claim.goal_revision == goal_revision(tx):
        receive_own_fact(tx, reminder)


def put_turn(
    tx: ContextTransaction,
    admission: InferenceAdmission,
    *,
    fact_id: MessageId,
    at: OccurredAt,
    turn: int | None,
    requested_at: OccurredAt | None,
    finished: RequestFinish,
    code_run_id: CodeRunId | None = None,
    progress_chain: str | None = None,
    progress: StepProgress | None = None,
) -> None:
    """Keep what one model request cost and what it led to."""

    origin = admission.origin
    head = sections_head(tx)
    answered = finished.reason != FAILED_REQUEST_FINISH_REASON
    usage = finished.usages[-1] if answered and finished.usages else None
    if (
        admission.model_id is not None
        and head.sent_chars
        and usage is not None
        and usage.input_tokens
    ):
        pair = head.sent_chars / usage.input_tokens
        previous = head.chars_per_token.get(admission.model_id, pair)
        head = head.model_copy(
            update={
                "chars_per_token": {
                    **head.chars_per_token,
                    admission.model_id: 0.3 * pair + 0.7 * previous,
                }
            }
        )
    if answered and not admission.maintenance:
        head = head.model_copy(
            update={
                "steps": (*head.steps, head.step_start),
                "step_start": head.version + 1,
            }
        )
    if finished.media is not None and finished.media.refused:
        head = head.model_copy(update={"refusals": (*head.refusals, finished.media)})
    tx.put(head.model_copy(update={"sent_chars": 0}))
    tx.put(
        InferenceTurnRecord(
            seq=next_number(tx, TURN, lambda row: row.seq),
            message_id=fact_id,
            run_id=origin.run_id,
            inference_id=origin.operation_id,
            turn=turn or 0,
            requested_at=requested_at,
            completed_at=at,
            model_id=admission.model_id,
            finish_reason=finished.reason,
            maintenance=admission.maintenance,
            usages=finished.usages,
            failure_codes=finished.failure_codes,
            code_run_id=code_run_id,
            work_item_ids=() if code_run_id is not None else _served_work(tx, origin),
            progress_chain=progress_chain,
            progress=progress,
        )
    )


def chain_progress(
    tx: ContextTransaction, chain: str, *, limit: int = PROGRESS_WINDOW
) -> tuple[StepProgress | None, ...]:
    """The verdicts of one chain's CodeRuns and rejected answers, newest first."""

    page = RowPage(lookup=("chain", chain), limit=limit, newest_first=True)
    settled = [item for _number, item in tx.page(CODE_RUN_SETTLEMENT, page)]
    rejected = [turn for _number, turn in tx.page(TURN, page)]
    if not rejected:
        return tuple(item.progress for item in settled)
    verdicts = [
        (record.settled_at or 0.0, item.progress)
        for item in settled
        if (record := tx.get(CODE_RUN_RECORD, str(item.claim.code_run_id))) is not None
    ]
    verdicts.extend((turn.completed_at, turn.progress) for turn in rejected)
    verdicts.sort(key=lambda verdict: verdict[0], reverse=True)
    return tuple(progress for _at, progress in verdicts[:limit])


def continued_inference(
    rows: RowReader, input_message_id: MessageId
) -> InferenceContextFull | None:
    """The full Inference whose work an input hands on, when it does."""

    entry = rows.get(INPUT, str(input_message_id))
    return (
        InferenceContextFull.model_validate(entry.body)
        if entry is not None and entry.name == INFERENCE_CONTEXT_FULL
        else None
    )


def unfinished_inputs(
    rows: RowReader, continued: InferenceContextFull
) -> tuple[MessageId, ...]:
    """Every input a full Inference claimed, the one its work answers first.

    An Inference may claim several inputs, and one that ran full may itself go
    on with the work of another. Each input stays claimed by the Inference that
    took it, so the claims say which. A reply does not take a message out: it
    may only say that the work has begun. A damaged one is handed on too: the
    next Inference reads that it is lost.
    """

    left: dict[MessageId, MessageId] = {}

    def hand_on(message_id: MessageId) -> None:
        # The work may name a Message by the id it was sent under.
        held = sound_input(rows, message_id)
        left.setdefault(message_id if held is None else held.message_id, message_id)

    hand_on(continued.input_message_id)
    seen: set[str] = set()
    holders = [str(continued.inference_origin.operation_id)]
    while holders:
        holder = holders.pop(0)
        if holder in seen:
            continue
        seen.add(holder)
        claimed = RowPage(lookup=("claimed_by", holder))
        for _number, entry in rows.readable(INPUT, claimed):
            if isinstance(entry, StoredRowInvalid):
                hand_on(MessageId(entry.key))
            elif entry.name == INFERENCE_CONTEXT_FULL:
                earlier = InferenceContextFull.model_validate(entry.body)
                hand_on(earlier.input_message_id)
                holders.append(str(earlier.inference_origin.operation_id))
            else:
                hand_on(entry.message_id)
        admission = rows.sound_row(INFERENCE, holder)
        if admission is not None and admission.continued_from is not None:
            holders.append(str(admission.continued_from))
    return tuple(left.values())


def replied_to(rows: RowReader, message_id: MessageId) -> bool:
    """Whether the Agent posted a reply to a message it received."""

    own = context_endpoint_id(context_of(rows).context_id)
    held = sound_input(rows, message_id)
    names = {message_id}
    if held is not None:
        names |= {held.message_id, held.source_message_id}
    return any(
        reply.sender_endpoint_id == own
        for name in names
        for reply in rows.where(MESSAGE, "reply_to", str(name))
    )


def work_input(tx: ContextTransaction, input_message_id: MessageId) -> MessageId:
    """The input an Inference's work answers, behind any that ran full."""

    continued = continued_inference(tx, input_message_id)
    return input_message_id if continued is None else continued.input_message_id


def inference_chain(tx: ContextTransaction, origin: ContextInferenceOrigin) -> str:
    """What an Inference counts progress on: its own chain, or its predecessor's."""

    continued = continued_inference(tx, origin.input_message_id)
    if continued is not None:
        return continued.progress_chain
    # A process loss can reach the same work inline or as a background wake.
    # Only a wake for that loss alone continues the submitting model's chain.
    entry = tx.get(INPUT, str(origin.input_message_id))
    if entry is not None and entry.name == CODE_RUN_SETTLED:
        admission = tx.get(INFERENCE, str(origin.operation_id))
        settled = settlement_of(tx, entry.body)
        code = tx.get(CODE_RUN, str(settled.claim.code_run_id))
        if (
            admission is not None
            and not admission.additional_input_ids
            and settled.outcome is CodeRunOutcome.INTERRUPTED
            and not settled.stopped_by_host
            and settled.progress_chain is not None
            and code is not None
            and code.inference_origin is not None
        ):
            return settled.progress_chain
    return f"inference:{origin.operation_id}"


def answered_work(
    tx: ContextTransaction, origin: ContextInferenceOrigin
) -> tuple[WorkItemId, ...]:
    """The delegated WorkItems whose request this Inference answers."""

    answered = work_input(tx, origin.input_message_id)
    return tuple(
        item.work_item_id for item in tx.where(WORK_ITEM, "request", str(answered))
    )


def next_number[RowT: BaseModel](
    tx: ContextTransaction, kind: RowKind[RowT], number: Callable[[RowT], int]
) -> int:
    """One more than the last row of a kind that numbers its rows."""

    last = latest(tx, kind)
    return 0 if last is None else number(last) + 1


def _require_open_context(
    tx: ContextTransaction, context_id: ContextId, subject: str
) -> None:
    context = tx.context
    if (
        context_id != context.context_id
        or context.lifecycle is not ContextLifecycle.OPEN
    ):
        raise ContextCommandRefused(f"{subject} requires its open Context")


def _has_turn(tx: ContextTransaction, inference_id: OperationId, turn: int) -> bool:
    """Whether this turn is recorded. Turns are recorded in order."""

    page = RowPage(lookup=("inference", str(inference_id)), limit=1, newest_first=True)
    return any(item.turn == turn for _number, item in tx.page(TURN, page))


def _put_request(
    tx: ContextTransaction,
    admission: InferenceAdmission,
    request: InferenceRequestRecorded,
    *,
    fact_id: MessageId,
    at: OccurredAt,
    source: MessageSource,
) -> None:
    tx.fact(fact_id, INFERENCE_REQUEST_RECORDED, request, at=at, source=source)
    put_turn(
        tx,
        admission,
        fact_id=fact_id,
        at=at,
        turn=request.inference_turn,
        requested_at=request.requested_at,
        finished=request.finish(),
        progress_chain=request.progress_chain,
        progress=request.progress,
    )


def record_open_request(
    tx: ContextTransaction,
    active: InferenceAdmission,
    *,
    at: OccurredAt,
    source: MessageSource,
) -> None:
    """Record the model request the ended Inference had open, once."""

    request, inference_id = tx.open_request, active.origin.operation_id
    if (
        request is None
        or request.origin.operation_id != inference_id
        or _has_turn(tx, inference_id, request.turn)
    ):
        return
    context_id = tx.context.context_id
    _put_request(
        tx,
        active,
        request.record(context_id),
        fact_id=MessageId(
            derive_intent_digest(
                "inference.request.interrupted",
                str(context_id),
                str(inference_id),
                str(request.turn),
            )
        ),
        at=at,
        source=source,
    )


def _keep_closing_text(
    tx: ContextTransaction,
    admission: InferenceAdmission,
    ended: InferenceEnded,
    completion: ModelCompletion,
    *,
    at: OccurredAt,
) -> None:
    """Keep the Inference's own closing text for the prompts after it."""

    text = completion.content.strip()
    if not text:
        return
    note = InferenceNote(
        inference_id=ended.inference_id,
        input_message_id=admission.origin.input_message_id,
        text=text[:INFERENCE_NOTE_CHARS],
        at=at,
    )
    tx.delete(*tx.all(NOTE)[: 1 - INFERENCE_NOTE_LIMIT])
    tx.put(note)
    if not admission.maintenance:
        append_to_tail(
            tx,
            ContextEntry(
                id=fact_entry_id(THOUGHT_KIND, str(note.inference_id)),
                kind=THOUGHT_KIND,
                text=note.text,
                sources=(str(note.inference_id),),
            ),
        )


def _claim_inputs_read_by_code(
    tx: ContextTransaction,
    origin: ContextInferenceOrigin,
    last_requested_at: OccurredAt | None,
) -> None:
    """Consume the pending messages this Inference's code read with `me.get`.

    Only code whose result the Inference received inline counts, and only a
    message that arrived before its last model request: that request showed
    the model what the code read. Any other still wakes the next Inference.
    """

    if last_requested_at is None:
        return
    read: set[str] = set()
    for record in tx.where(CODE_RUN_RECORD, "inference", str(origin.operation_id)):
        settlement = tx.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))
        if settlement is None or not settlement.claimed_inline:
            continue
        for summary in settlement.operations:
            if (
                summary.name != OBJECT_GET
                or summary.outcome is not OperationOutcome.SUCCEEDED
            ):
                continue
            operation = tx.get(OPERATION, str(summary.operation_id))
            arguments: JsonValue = (
                None if operation is None else operation.request.arguments
            )
            if isinstance(arguments, dict) and isinstance(
                object_id := arguments.get("object_id"), str
            ):
                read.add(object_id)
    if not read:
        return
    claim = InputClaim(
        kind=InputClaimKind.INFERENCE, consumer_id=str(origin.operation_id)
    )
    tx.put(
        *(
            entry.model_copy(update={"claimed_by": claim})
            for entry in sound_inputs(tx, "unclaimed")
            if entry.channel_id is not None
            and not read.isdisjoint((entry.source_message_id, entry.message_id))
            and entry.at < last_requested_at
        )
    )


def _served_work(
    tx: ContextTransaction, origin: ContextInferenceOrigin
) -> tuple[WorkItemId, ...]:
    """The WorkItems an Inference answered or changed through its CodeRuns."""

    return tuple(
        dict.fromkeys(
            (
                *answered_work(tx, origin),
                *(
                    identity
                    for record in tx.where(
                        CODE_RUN_RECORD, "changed_work_in", str(origin.operation_id)
                    )
                    for identity in record.work_item_ids
                ),
            )
        )
    )


INFERENCE_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    END_INFERENCE: row_command(EndInference, end_inference),
    END_FULL_INFERENCE: row_command(EndFullInference, end_full_inference),
    TERMINATE_INFERENCE: row_command(TerminateInference, terminate_inference),
    RECORD_INFERENCE_REQUEST: row_command(RecordInferenceRequest, record_request),
    CLAIM_CODE_RUN: row_command(ClaimCodeRun, claim_code_run),
    CANCEL_CODE_RUN: row_command(CancelCodeRun, cancel_code_run),
    REMIND_CODE_RUN: row_command(RemindCodeRun, remind_code_run),
    REQUEST_MAINTENANCE: row_command(RequestMaintenance, ask_for_maintenance),
    RECORD_INFERENCE_PROMPT: row_command(RecordInferencePrompt, record_prompt),
}


__all__ = [
    "CODE_RUN_CANCEL_REQUESTED",
    "CODE_RUN_CLAIMED",
    "INFERENCE_COMMANDS",
    "answered_work",
    "chain_progress",
    "continued_inference",
    "end_lifecycle",
    "inference_chain",
    "next_number",
    "put_turn",
    "record_open_request",
    "require_open_inference",
    "stop_inference",
    "work_input",
]
