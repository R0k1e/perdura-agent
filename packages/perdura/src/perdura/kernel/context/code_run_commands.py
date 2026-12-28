"""Submit a CodeRun, and settle it: the two Commands that carry what code did.

Submitting keeps the code, the turn that wrote it and the record a person finds
it by. Settling ends the code in one transaction: its reads and writes of files
become Operations, its context edit applies or does not, its namespace becomes
the Context's, what it claimed and never read is given back, and its result
becomes an input when nobody received it.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import NamedTuple

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import CallOutcome, call_outcome_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_read_capture import FILE_READ_OPERATION
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message import MessageMeta
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import SubscriptionHoldReason
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.shell_denial import SHELL_BOUNDARY_DENIED
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.effect import ToolEffect
from perdura.kernel.communication.card_queries import pending_card
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_NAMESPACE_OBSERVED,
    CODE_RUN_SUBMITTED,
    SETTLE_CODE_RUN,
    SettleCodeRun,
    SubmitCodeRun,
    with_refusals,
)
from perdura.kernel.context.code_run_shown import shown_entries
from perdura.kernel.context.code_run_state import (
    CODE_RUN_GOAL_CHANGED,
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunId,
    CodeRunNameCollision,
    CodeRunOperationSummary,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettled,
    CodeRunSettlement,
    CodeRunStillRunning,
    CodeRunSubmission,
    InferenceAdmission,
    InferencePhase,
    NamespaceChange,
    NamespaceView,
    NamespaceWriter,
    RequestFinish,
    VariableLifetime,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_editing import (
    CONTEXT_EDITED,
    ContextEdited,
    apply_context_edit,
    instructions_entry,
    staged_revision,
)
from perdura.kernel.context.context_sections import ContextSegment
from perdura.kernel.context.context_tail import (
    CODE_KIND,
    fact_entry_id,
    settlement_entry,
    tool_gists,
)
from perdura.kernel.context.events.firing_rows import (
    firing_chain,
    hold_subscription,
    last_judged_firing,
    pause_unreadable,
    ran_beside_a_pause,
    record_firing_end,
    take_pending_firing,
)
from perdura.kernel.context.file_permissions import reported_shell_write
from perdura.kernel.context.inference_commands import (
    answered_work,
    chain_progress,
    end_lifecycle,
    inference_chain,
    next_number,
    put_turn,
    require_open_inference,
)
from perdura.kernel.context.open_code import open_code_runs
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    GROUNDED_WRITE_VERSION,
    INFERENCE,
    MESSAGE,
    NAMESPACE,
    NAMESPACE_VIEW,
    OPERATION,
    SECTION_ENTRY,
    WORK_ITEM,
    ContextTransaction,
    context_of,
    latest,
)
from perdura.kernel.context.section_rows import (
    append_to_tail,
    read_tail,
    sections_head,
)
from perdura.kernel.context.source_rows import edit_sources
from perdura.kernel.context.stored_entries import code_reference, shown_entry
from perdura.kernel.context.submitted_code import code_of, submitted_fact
from perdura.kernel.context.work.operations import operation_work_item_id
from perdura.kernel.execution.captured_file_operations import (
    CapturedFileOperations,
    source_reads_record,
)
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    current_state_entries,
)
from perdura.kernel.execution.grounded_write_gate import (
    GroundedWriteVersion,
    merge_grounded_write_versions,
    operation_grounded_write_versions,
)
from perdura.kernel.execution.models import StepProgress, text_sha256
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.execution.namespace_observation import StepNamespaceChangeCounts
from perdura.kernel.execution.observation_deltas import (
    NamespaceDiffKind,
    NamespaceItemDelta,
    code_head_call,
    step_namespace_change_counts,
    variable_deltas_between,
)
from perdura.kernel.execution.progress import (
    code_run_observation_digest,
    code_run_state_changed,
    execution_progress,
)
from perdura.kernel.inbox.claims import (
    end_inputs,
    end_old_news,
    ended_by_cancel,
    goal_revision,
    receive_own_fact,
    release_inputs,
    settlement_wakes,
)
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    CODE_ENDED_BEFORE_APPROVAL,
    OperationEnd,
    RecordOperation,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.kernel.syscall.operation_rows import record_operation
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    MessageId,
    OperationId,
    SubscriptionId,
    WorkItemId,
)
from perdura.primitive.text import clip_list

STRUCTURED_INPUT_SUFFIXES = frozenset(
    {".json", ".jsonl", ".yaml", ".yml", ".toml", ".csv", ".tsv", ".xml"}
)
UNSHOWN_STRUCTURED_INPUT_LIMIT = 5
_FINISHED = frozenset({CodeRunOutcome.SUCCEEDED, CodeRunOutcome.NEEDS_DECISION})


def submit_code_run(tx: ContextTransaction, data: SubmitCodeRun) -> None:
    """Keep one program to run, and the model turn that wrote it."""

    submission, origin = data.submission, data.submission.inference_origin
    _require_submission(tx, submission)
    admission = None if origin is None else require_open_inference(tx, origin)
    if submission.maintenance:
        _require_maintenance(tx, submission, admission)
    fired_message_id = None
    if submission.unreadable is None:
        fired_message_id = take_pending_firing(tx, submission)
    else:
        pause_unreadable(tx, submission, submission.unreadable)
    submission = submission.model_copy(
        update={"name_collisions": _name_collisions(tx, submission)}
    )
    tx.put(submission.model_copy(update={"submitted_at": data.occurred_at}))
    code = submission.canonical_code
    tx.fact(
        data.message_id,
        CODE_RUN_SUBMITTED,
        submitted_fact(submission.code_run_id, data.provider_completion, code),
        at=data.occurred_at,
        source=data.source,
        caused_by=fired_message_id,
    )
    tx.index_values(submission)
    wrote_it = admission is not None and data.provider_completion is not None
    tx.put(
        CodeRunRecord(
            seq=next_number(tx, CODE_RUN_RECORD, lambda row: row.seq),
            code_run_id=submission.code_run_id,
            submitted_message_id=data.message_id,
            submitted_at=data.occurred_at,
            origin=submission.origin,
            title=submission.title,
            inference_id=None if origin is None else origin.operation_id,
            run_id=None if origin is None else origin.run_id,
            turn_message_id=data.message_id if wrote_it else None,
            subscription_id=submission.subscription_id,
            fired_message_id=fired_message_id,
            unreadable=submission.unreadable,
            work_item_ids=() if origin is None else answered_work(tx, origin),
            head_call=data.head_call if code is None else code_head_call(code),
        ),
    )
    if admission is None:
        return
    if not admission.maintenance:
        append_to_tail(tx, code_reference(tx, submission.code_run_id))
    if data.provider_completion is not None:
        put_turn(
            tx,
            admission,
            fact_id=data.message_id,
            at=data.occurred_at,
            turn=submission.inference_turn,
            requested_at=data.requested_at,
            finished=RequestFinish.of_completion(
                ModelCompletion.model_validate(data.provider_completion)
            ),
            code_run_id=submission.code_run_id,
        )
    if submission.inference_turn is None:
        # Code called in a turn goes on with its Inference; any other ends it.
        end_lifecycle(
            tx,
            admission,
            InferencePhase.SUCCEEDED,
            fact_id=data.message_id,
            at=data.occurred_at,
        )


def settle_code_run(tx: ContextTransaction, data: SettleCodeRun) -> None:
    """End one running CodeRun with everything it did."""

    claim = data.settlement.claim
    submission = tx.get(CODE_RUN, str(claim.code_run_id))
    if submission is None or tx.get(CODE_RUN_CLAIM, str(claim.claim_id)) != claim:
        raise ContextCommandRefused("Code settlement does not match a running claim")
    ended = frozenset(_end_calls_that_need_this_code(tx, data))
    # Reading a file is not something the code did to anything, so it neither
    # shows in the settlement nor counts as progress.
    operations = tuple(
        operation
        for operation in tx.where(OPERATION, "claim", str(claim.claim_id))
        if operation.request.name not in {TOOL_OUTCOME_SYSCALL, FILE_READ_OPERATION}
    )
    changed_work = _changed_work(tx, operations)
    fact, observed = _settlement(tx, data, submission, operations, ended)
    _record_files(tx, fact, data)
    fact = _apply_context_edit(tx, data, fact, submission)
    if fact.captured_files is not None:
        unseen = _unshown_inputs(tx, fact.captured_files)
        if unseen:
            fact = fact.model_copy(
                update={"context_notes": (*fact.context_notes, *unseen)}
            )
    settled = CodeRunSettled(code_run_id=claim.code_run_id)
    tx.fact(
        data.message_id,
        CODE_RUN_SETTLED,
        settled,
        at=data.occurred_at,
        source=data.source,
    )
    tx.index_values(fact)
    _commit_namespace(tx, data, fact, submission)
    tx.delete(claim)
    tx.put(fact.current_projection())
    record = tx.get(CODE_RUN_RECORD, str(claim.code_run_id))
    if record is not None:
        record_firing_end(tx, record, fact.outcome, data.occurred_at)
        tx.put(
            record.model_copy(
                update={
                    "settled_message_id": data.message_id,
                    "settled_at": data.occurred_at,
                    "work_item_ids": tuple(
                        dict.fromkeys((*record.work_item_ids, *changed_work))
                    ),
                    "namespace_change_counts": (
                        None if observed is None else observed.counts
                    ),
                }
            )
        )
    if (
        submission.subscription_id is not None
        and submission.unreadable is None
        and fact.progress_limited
    ):
        hold_subscription(
            tx,
            submission.subscription_id,
            reason=SubscriptionHoldReason.OUTCOME_UNKNOWN
            if fact.progress is None
            else SubscriptionHoldReason.CONSECUTIVE_FAILURES,
        )
    end_old_news(
        tx,
        lambda entry: (
            entry.name == CODE_RUN_STILL_RUNNING
            and CodeRunStillRunning.model_validate(entry.body).claim_id
            == claim.claim_id
        ),
    )
    if fact.wakes:
        receive_own_fact(tx, settled)
    release_inputs(tx, fact.unread_answers)
    shown = tx.get(SECTION_ENTRY, fact_entry_id(CODE_KIND, str(submission.code_run_id)))
    if fact.wakes or (shown is not None and shown.segment is ContextSegment.TAIL):
        append_to_tail(tx, settlement_entry(fact, tool_gists(tx, fact)))
        if not fact.claimed_inline:
            for entry in shown_entries(tx, fact):
                append_to_tail(tx, entry)
    if observed is not None:
        tx.fact(
            derive_message_id(CommandId(str(data.message_id)), 2),
            CODE_RUN_NAMESPACE_OBSERVED,
            observed.change,
            at=data.occurred_at,
            source=data.source,
            caused_by=data.message_id,
        )
        tx.put(observed.view)
    end_inputs(tx)


def _require_submission(tx: ContextTransaction, submission: CodeRunSubmission) -> None:
    context = tx.context
    if submission.context_id != context.context_id:
        raise ContextCommandRefused("Code submission belongs to another Context")
    if context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("Context is not open for code submissions")
    if submission.goal_revision != goal_revision(tx):
        raise ContextCommandRefused("Code submission belongs to a superseded goal")
    if submission.conversation_reply_to is not None and not _is_owned_request(
        tx, submission.conversation_reply_to
    ):
        raise ContextCommandRefused(
            "Inference requires an owned Dashboard or Workspace handoff message"
        )
    code_run_id = str(submission.code_run_id)
    if (
        tx.get(CODE_RUN, code_run_id) is not None
        or tx.get(CODE_RUN_SETTLEMENT, code_run_id) is not None
    ):
        raise ContextCommandRefused("Code submission identity already exists")


def _require_maintenance(
    tx: ContextTransaction,
    submission: CodeRunSubmission,
    admission: InferenceAdmission | None,
) -> None:
    staged = sections_head(tx).maintenance
    if (
        admission is None
        or not admission.maintenance
        or staged is None
        or staged.inference_id != admission.origin.operation_id
        or submission.conversation_reply_to is not None
    ):
        raise ContextCommandRefused(
            "Maintenance code requires its own Maintenance inference"
        )


def _is_owned_request(tx: ContextTransaction, message_id: MessageId) -> bool:
    """Whether a person, or the Agent above a Workspace, wrote this to it."""

    posted, context = tx.get(MESSAGE, str(message_id)), tx.context
    if posted is None or not isinstance(posted.content, TextMessageContent):
        return False
    own, parent = context.context_id, context.parent_context_id
    return (
        posted.channel_id == operator_channel_id(own)
        and posted.sender_endpoint_id == dashboard_endpoint_id(own)
    ) or (
        context.layer is AgentRole.WORKSPACE
        and parent is not None
        and posted.channel_id == parent_context_channel_id(own, parent)
        and posted.sender_endpoint_id == context_endpoint_id(parent)
    )


def _name_collisions(
    tx: ContextTransaction, submission: CodeRunSubmission
) -> tuple[CodeRunNameCollision, ...]:
    """The names this code writes that unsettled code writes too. Both run."""

    written = frozenset(submission.write_names)
    if not written:
        return ()
    return tuple(
        CodeRunNameCollision(name=name, code_run_id=other.code_run_id)
        for other in open_code_runs(tx)
        for name in sorted(written.intersection(other.write_names))
    )


def _end_calls_that_need_this_code(
    tx: ContextTransaction, data: SettleCodeRun
) -> Iterator[OperationId]:
    """End the calls that wait for a person and that only this code could use.

    Gives those the model is told of: a person who cancelled the work asked for
    none of it again.
    """

    claim = data.settlement.claim
    cancelled = ended_by_cancel(context_of(tx), claim)
    for operation in tx.where(OPERATION, "claim", str(claim.claim_id)):
        if (
            operation.phase is not OperationPhase.REQUEST_COMMITTED
            or operation.authorization is None
            or not operation.authorization.needs_its_code
        ):
            continue
        identity = operation.operation_id
        record_operation(
            tx,
            RecordOperation(
                operation_id=identity,
                occurred_at=data.occurred_at,
                end=OperationEnd(
                    outcome=OperationOutcome.CANCELLED,
                    error=SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=CODE_ENDED_BEFORE_APPROVAL,
                        developer=DeveloperDiagnostic(
                            summary="The code that needed this call ended before "
                            "a person decided"
                        ),
                        agent_sentence=call_outcome_sentence(
                            str(operation.request.name),
                            CallOutcome.NOT_STARTED,
                            "its code ended before a person decided, and only that "
                            "code could use it",
                        ),
                        details={"operation_id": str(identity)},
                    ),
                ),
                end_message_id=derive_message_id(
                    derive_syscall_command_id(identity, "code-ended"), 0
                ),
            ),
        )
        if not cancelled:
            yield identity


def _settlement(
    tx: ContextTransaction,
    data: SettleCodeRun,
    submission: CodeRunSubmission,
    operations: tuple[NativeOperationRecord, ...],
    ended_with_it: frozenset[OperationId],
) -> tuple[CodeRunSettlement, _ObservedNamespace | None]:
    """What the code reported, with everything the Context decides about it."""

    origin = submission.inference_origin
    admission = (
        None if origin is None else tx.sound_row(INFERENCE, str(origin.operation_id))
    )
    fact = data.settlement.model_copy(
        update={
            "inference_skill_pins": None
            if admission is None
            else admission.current_execution_skills,
            "conversation_reply_to": None
            if origin is None
            else submission.conversation_reply_to,
            "claimed_message_id": submission.claimed_message_id,
            "operations": tuple(
                CodeRunOperationSummary(
                    operation_id=operation.operation_id,
                    name=operation.request.name,
                    outcome=operation.outcome,
                    certainty=operation.certainty,
                    ended_with_its_code=operation.operation_id in ended_with_it,
                )
                for operation in operations
            ),
            "unread_answers": tuple(_unread_answers(tx, operations)),
        }
    )
    fact = with_refusals(_ended_by_change(tx, fact), operations)
    observed = _observed_namespace(tx, data, fact, submission)
    chain, progress = _progress(tx, submission, fact, operations, observed)
    limit = 3 if submission.subscription_id is not None else data.progress_limit
    limited = submission.unreadable is not None or (
        submission.subscription_id is not None and _effect_unknown(fact, operations)
        if progress is None
        else progress.streak >= limit
    )
    # An Inference that ended, or stopped waiting, leaves the result to wake
    # the Agent as background code does.
    inline = data.awaited and _still_awaits(tx, submission, admission)
    settled = fact.model_copy(
        update={
            "progress_chain": chain,
            "progress": progress,
            "progress_limited": limited,
            "claimed_inline": inline,
            "wakes": settlement_wakes(
                tx, submission, fact, claimed_inline=inline, progress_limited=limited
            ),
        }
    )
    return settled, observed


def _unread_answers(
    tx: ContextTransaction, operations: tuple[NativeOperationRecord, ...]
) -> Iterator[MessageId]:
    """The answers calls of this code claimed and never returned to it."""

    for operation in operations:
        if (
            operation.outcome is OperationOutcome.SUCCEEDED
            # An answer to a call's approval was for that call alone.
            or operation.authorization is not None
        ):
            continue
        for entry in sound_inputs(tx, "claimed_by", str(operation.operation_id)):
            if (
                not entry.ended
                and entry.claimed_by is not None
                and entry.claimed_by.kind is InputClaimKind.CODE
            ):
                yield entry.message_id


def _ended_by_change(
    tx: ContextTransaction, fact: CodeRunSettlement
) -> CodeRunSettlement:
    """Cancel code whose Context moved on before it could commit."""

    superseded = fact.claim.goal_revision != goal_revision(tx)
    unexplained = fact.outcome not in {
        CodeRunOutcome.CANCELLED,
        CodeRunOutcome.INTERRUPTED,
    } or (fact.outcome is CodeRunOutcome.CANCELLED and not fact.detail)
    committed = fact.namespace_commit
    if committed is not None and (
        superseded
        or committed.predecessor != tx.get(NAMESPACE, "singleton")
        or tx.context.lifecycle is not ContextLifecycle.OPEN
    ):
        fact = fact.model_copy(
            update={
                "outcome": CodeRunOutcome.CANCELLED,
                "namespace_commit": None,
                "decision": None,
                # Code already cancelled keeps the reason it was cancelled for.
                "detail": fact.detail
                if fact.outcome is CodeRunOutcome.CANCELLED
                else "The Context changed before its CodeRun namespace could commit",
            }
        )
    if unexplained and superseded:
        # The refusal of its next call can end this code before the Host
        # cancels it. Either way it ended because its instructions changed.
        fact = fact.model_copy(
            update={
                "outcome": CodeRunOutcome.CANCELLED,
                "decision": None,
                "detail": CODE_RUN_GOAL_CHANGED,
            }
        )
    return fact


def _progress(
    tx: ContextTransaction,
    submission: CodeRunSubmission,
    fact: CodeRunSettlement,
    operations: tuple[NativeOperationRecord, ...],
    observed: _ObservedNamespace | None,
) -> tuple[str | None, StepProgress | None]:
    """What this code counts progress on, and whether it made any."""

    origin = submission.inference_origin
    if submission.unreadable is not None and submission.subscription_id is not None:
        # No firing ran. It says why the subscription paused, as the last one does.
        return firing_chain(submission.subscription_id), None
    if submission.subscription_id is not None:
        return firing_chain(submission.subscription_id), _firing_progress(
            tx, submission.subscription_id, fact, operations
        )
    if origin is None:
        return None, None
    chain = inference_chain(tx, origin)
    if fact.outcome is CodeRunOutcome.CANCELLED:
        return chain, None
    succeeded = fact.outcome in _FINISHED
    return chain, execution_progress(
        new_input=False,
        state_changed=code_run_state_changed(
            succeeded=succeeded,
            namespace_changed=observed is not None and observed.counts.changed,
            operations=operations,
        ),
        observation_digest=code_run_observation_digest(
            code=code_of(tx, submission.code_run_id),
            outcome=fact.outcome.value,
            failed=not succeeded,
            exception_type=fact.exception_type,
            failed_line=None if fact.stopped_at is None else fact.stopped_at.line,
            printed_sha256=fact.printed_sha256,
            value_excerpt=fact.value_excerpt,
            inputs_digest=text_sha256(submission.inputs.model_dump_json()),
            operations=operations,
        ),
        earlier=chain_progress(tx, chain),
    )


def _firing_progress(
    tx: ContextTransaction,
    subscription_id: SubscriptionId,
    fact: CodeRunSettlement,
    operations: tuple[NativeOperationRecord, ...],
) -> StepProgress | None:
    """A firing's verdict: only failures in a row since the last pause add up.

    None for one that was cancelled, that the Host stopped or that ran beside
    the one that paused, which count as nothing, and for one with an unknown
    effect, which pauses by itself. An unanswered shell refusal leaves the
    streak where it was until the person decides.
    """

    if (
        fact.outcome is CodeRunOutcome.CANCELLED
        or fact.stopped_by_host
        or _effect_unknown(fact, operations)
        or ran_beside_a_pause(tx, subscription_id, fact.claim.code_run_id)
    ):
        return None
    if fact.failed_operation_id is not None:
        failed = next(
            (op for op in operations if op.operation_id == fact.failed_operation_id),
            None,
        )
        if (
            failed is not None
            and failed.error is not None
            and failed.error.code == SHELL_BOUNDARY_DENIED
        ):
            requirement = reported_shell_write(failed.error.details)
            if (
                requirement is not None
                and pending_card(
                    tx,
                    requirement,
                    goal_epoch=tx.context.permission_goal_epoch,
                    subscription_id=subscription_id,
                    waits_for_decision=True,
                )
                is not None
            ):
                return None
    last = last_judged_firing(tx, subscription_id)
    failures = (
        0
        if last is None or last.progress is None or last.progress_limited
        else last.progress.streak
    )
    return StepProgress(
        observation_digest=text_sha256(fact.outcome.value),
        new_input=False,
        state_changed=False,
        streak=0 if fact.outcome in _FINISHED else failures + 1,
    )


def _effect_unknown(
    fact: CodeRunSettlement, operations: tuple[NativeOperationRecord, ...]
) -> bool:
    """Whether lost code left a call that may have changed something.

    An orderly stop of the Host ended the code and its calls itself. A call that
    only observes or waits can run again without harm, and one with a recorded
    end is known.
    """

    return (
        fact.outcome is CodeRunOutcome.INTERRUPTED
        and not fact.stopped_by_host
        and any(
            operation.certainty is OperationOutcomeCertainty.MAY_HAVE_RUN
            and operation.request.tool_effect is not ToolEffect.OBSERVE
            and operation.request.name not in WAIT_ONLY_SYSCALLS
            for operation in operations
        )
    )


def _still_awaits(
    tx: ContextTransaction,
    submission: CodeRunSubmission,
    admission: InferenceAdmission | None,
) -> bool:
    """Whether the Inference that waits for this code inline is still open."""

    context = tx.context
    return (
        admission is not None
        and admission.lifecycle is not None
        and admission.origin == submission.inference_origin
        and admission.lifecycle.phase is InferencePhase.QUEUED
        and admission.goal_revision == goal_revision(tx)
        and context.lifecycle is ContextLifecycle.OPEN
        and not context.paused
    )


def _changed_work(
    tx: ContextTransaction, operations: tuple[NativeOperationRecord, ...]
) -> tuple[WorkItemId, ...]:
    """The WorkItems this code changed through its calls."""

    return tuple(
        identity
        for operation in operations
        if (identity := operation_work_item_id(operation)) is not None
        and tx.get(WORK_ITEM, str(identity)) is not None
    )


def _unshown_inputs(
    tx: ContextTransaction, captures: CapturedFileOperations
) -> tuple[str, ...]:
    """A read grounds a write, but only showing or writing the bytes supplies a sample."""
    paths: dict[str, None] = {}
    for read in captures.reads:
        if PurePosixPath(read.path).suffix.lower() not in STRUCTURED_INPUT_SUFFIXES:
            continue
        version = GroundedWriteVersion(path=read.path, sha256=read.content_hash)
        known = tx.get(
            GROUNDED_WRITE_VERSION, *GROUNDED_WRITE_VERSION.identity(version)
        )
        if known is not None and not known.sampled:
            paths[read.path] = None
    if not paths:
        return ()
    calls = [f"await show(path={path!r})" for path in paths]
    return (
        "Read without a sample. Check with "
        + clip_list(calls, UNSHOWN_STRUCTURED_INPUT_LIMIT),
    )


def _record_files(
    tx: ContextTransaction, fact: CodeRunSettlement, data: SettleCodeRun
) -> None:
    """Keep the files the code read and wrote as Operations it finished."""

    context_id = fact.claim.context_id
    origin = CodeRunOperationOrigin(claim_message_id=fact.claim.claim_id)
    anchor = MessageMeta(
        id=data.message_id,
        name=CODE_RUN_SETTLED,
        at=data.occurred_at,
        source=data.source,
    )
    files = (
        ()
        if fact.captured_files is None
        else fact.captured_files.records(
            context_id=context_id, run_id=None, origin=origin, anchor=anchor
        )
    )
    reads = (
        ()
        if fact.source_reads is None
        else (
            source_reads_record(
                fact.source_reads, context_id=context_id, origin=origin, anchor=anchor
            ),
        )
    )
    for operation in (*files, *reads):
        if tx.get(OPERATION, str(operation.operation_id)) is not None:
            raise ContextCommandRefused("A captured file is already an Operation")
        tx.put(operation)
    for operation in files:
        for version in operation_grounded_write_versions(operation):
            held = tx.get(
                GROUNDED_WRITE_VERSION, *GROUNDED_WRITE_VERSION.identity(version)
            )
            tx.put(
                *merge_grounded_write_versions(
                    () if held is None else (held,), (version,)
                )
            )


def _apply_context_edit(
    tx: ContextTransaction,
    data: SettleCodeRun,
    fact: CodeRunSettlement,
    submission: CodeRunSubmission,
) -> CodeRunSettlement:
    """Apply the context edit this code left, and say what held.

    It is applied by its own fact before the settlement, against what the code
    read; the settlement keeps only what the Agent is told about it.
    """

    edit = fact.context_edit
    if edit is None:
        return fact
    fact = fact.model_copy(update={"context_edit": None})
    if fact.outcome not in _FINISHED:
        return fact.model_copy(
            update={
                "context_notes": (
                    "The CodeRun did not finish, so its me.context edits "
                    "did not apply.",
                )
            }
        )
    head = sections_head(tx)
    tail = (
        tuple(item.entry for item in read_tail(tx))
        if head.pending is None
        else head.pending
    )
    origin, staged = submission.inference_origin, head.maintenance
    maintaining = (
        staged.inference_id
        if submission.maintenance
        and origin is not None
        and staged is not None
        and staged.inference_id == origin.operation_id
        else None
    )
    revision = staged_revision(head, inference_id=maintaining)
    sources = edit_sources(
        tx,
        tail
        if revision is None
        else (*revision.standing, *revision.history, *revision.tail),
        edit,
        fact.claim,
        submission,
    )
    after = apply_context_edit(
        head,
        tail,
        edit,
        shown=lambda entry: shown_entry(tx, entry),
        instructions=instructions_entry(tx.context),
        current_state=lambda: current_state_entries(StateReading(tx)),
        author=str(fact.claim.claim_id),
        maintenance_run=None,
        maintenance_inference=maintaining,
        links=sources,
    )
    tx.fact(
        derive_message_id(CommandId(str(data.message_id)), 1),
        CONTEXT_EDITED,
        ContextEdited(
            claim_id=fact.claim.claim_id,
            maintenance_inference=maintaining,
            edit=edit,
            sources=sources,
        ),
        at=data.occurred_at,
        source=data.source,
    )
    tx.put(after.head)
    return fact.model_copy(update={"context_notes": after.notes})


def _commit_namespace(
    tx: ContextTransaction,
    data: SettleCodeRun,
    fact: CodeRunSettlement,
    submission: CodeRunSubmission,
) -> None:
    committed = fact.namespace_commit
    if committed is None:
        return
    if (
        committed.generation.step_terminal_message_id != data.message_id
        # Maintenance curates the context; what its code binds is not the
        # Agent's namespace.
        or submission.maintenance
    ):
        raise ContextCommandRefused(
            "CodeRun namespace must extend its current Context head at settlement"
        )
    tx.put(
        NamespaceLineageEntry(
            code_run_claim_id=fact.claim.claim_id, generation=committed.generation
        )
    )


class _ObservedNamespace(NamedTuple):
    view: NamespaceView
    change: NamespaceChange
    counts: StepNamespaceChangeCounts


def _observed_namespace(
    tx: ContextTransaction,
    data: SettleCodeRun,
    fact: CodeRunSettlement,
    submission: CodeRunSubmission,
) -> _ObservedNamespace | None:
    """What the code left, who wrote each value, and what that changed."""

    if data.namespace is None or fact.namespace_commit is None:
        return None
    observation = AgentDataPlaneNamespaceObservation.model_validate(data.namespace)
    previous = latest(tx, NAMESPACE_VIEW)
    earlier = None if previous is None else previous.observed()
    variable_deltas = variable_deltas_between(observation, earlier)
    if earlier is not None:
        observation = _with_kept_writers(observation, earlier, variable_deltas)
    counts = step_namespace_change_counts(
        observation, earlier, variable_deltas=variable_deltas
    )
    claims = {
        str(claim)
        for claim in (
            *(variable.last_changed_step_id for variable in observation.variables),
            *(function.last_modified_step_id for function in observation.functions),
        )
        if claim is not None
    }
    view = NamespaceView(
        key=str(fact.claim.code_run_id),
        lifetimes=_lifetimes(previous, variable_deltas, fact.claim.code_run_id),
        claim_id=fact.claim.claim_id,
        observation=observation.model_dump(mode="json"),
        writers=tuple(
            writer
            for claim_id in sorted(claims)
            if (writer := _writer(tx, claim_id, fact.claim, submission, previous))
            is not None
        ),
    )
    return _ObservedNamespace(
        view, _namespace_change(view, observation, earlier), counts
    )


def _lifetimes(
    prior: NamespaceView | None,
    deltas: tuple[NamespaceItemDelta, ...],
    code_run_id: CodeRunId,
) -> tuple[VariableLifetime, ...]:
    bound = (
        {}
        if prior is None
        else {item.name: item for item in prior.lifetimes if item.removed_by is None}
    )
    for delta in deltas:
        name = delta.public_path
        earlier = bound.get(name)
        if delta.kind is NamespaceDiffKind.ADDED:
            bound[name] = VariableLifetime(name=name, created_by=code_run_id, writes=1)
        elif earlier is not None:
            if delta.kind is NamespaceDiffKind.REMOVED:
                bound[name] = earlier.model_copy(update={"removed_by": code_run_id})
            else:
                bound[name] = earlier.model_copy(update={"writes": earlier.writes + 1})
    return tuple(bound.values())


def _namespace_change(
    view: NamespaceView,
    observation: AgentDataPlaneNamespaceObservation,
    earlier: AgentDataPlaneNamespaceObservation | None,
) -> NamespaceChange:
    """The view without what the one before it says in the same words."""

    known = {} if earlier is None else _by_path(earlier)
    bound = _by_path(observation)
    changed = {path: item for path, item in bound.items() if known.get(path) != item}
    variables = tuple(
        item for item in observation.variables if item.public_path in changed
    )
    functions = tuple(
        item for item in observation.functions if item.public_path in changed
    )
    written = {
        *(item.last_changed_step_id for item in variables),
        *(item.last_modified_step_id for item in functions),
    }
    return NamespaceChange(
        claim_id=view.claim_id,
        changed=observation.model_copy(
            update={
                "variables": variables,
                "functions": functions,
                "handles": tuple(
                    item for item in observation.handles if item.public_path in changed
                ),
                "flat_handle_container_public_paths": (
                    observation.flat_handle_container_public_paths.intersection(changed)
                ),
            }
        ).model_dump(mode="json"),
        removed=tuple(sorted(known.keys() - bound.keys())),
        writers=tuple(item for item in view.writers if item.claim_id in written),
    )


def _by_path(
    observation: AgentDataPlaneNamespaceObservation,
) -> dict[
    str,
    AgentDataPlaneVariable | AgentDataPlaneFunction | AgentDataPlaneHandleObservation,
]:
    return {
        item.public_path: item
        for item in (
            *observation.variables,
            *observation.functions,
            *observation.handles,
        )
    }


def _with_kept_writers(
    observation: AgentDataPlaneNamespaceObservation,
    earlier: AgentDataPlaneNamespaceObservation,
    variable_deltas: tuple[NamespaceItemDelta, ...],
) -> AgentDataPlaneNamespaceObservation:
    """Name the earlier writer of a value the code only touched.

    The sandbox stamps assignments and mutable accesses. A value that did not
    change keeps the writer the last view named.
    """

    unchanged = {
        variable.public_path: variable.last_changed_step_id
        for variable in earlier.variables
    }
    for delta in variable_deltas:
        unchanged.pop(delta.public_path, None)

    def kept(variable: AgentDataPlaneVariable) -> AgentDataPlaneVariable:
        stamped = variable.last_changed_step_id
        writer = unchanged.get(variable.public_path, stamped)
        return (
            variable
            if writer == stamped
            else variable.model_copy(update={"last_changed_step_id": writer})
        )

    return observation.model_copy(
        update={"variables": tuple(kept(item) for item in observation.variables)}
    )


def _writer(
    tx: ContextTransaction,
    claim_id: str,
    settling: CodeRunClaim,
    submission: CodeRunSubmission,
    previous: NamespaceView | None,
) -> NamespaceWriter | None:
    if claim_id == settling.claim_id:
        return NamespaceWriter(
            claim_id=settling.claim_id,
            code_run_id=settling.code_run_id,
            title=submission.title,
        )
    running = tx.get(CODE_RUN_CLAIM, claim_id)
    if running is not None:
        beside = tx.get(CODE_RUN, str(running.code_run_id))
        return NamespaceWriter(
            claim_id=running.claim_id,
            code_run_id=running.code_run_id,
            title=None if beside is None else beside.title,
        )
    known = None if previous is None else previous.writer(claim_id)
    if known is not None:
        return known
    for record in tx.where(CODE_RUN_RECORD, "claim", claim_id):
        return NamespaceWriter(
            claim_id=MessageId(claim_id), code_run_id=record.code_run_id
        )
    return None


CODE_RUN_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    SUBMIT_CODE_RUN: row_command(SubmitCodeRun, submit_code_run),
    SETTLE_CODE_RUN: row_command(SettleCodeRun, settle_code_run),
}


__all__ = ["CODE_RUN_COMMANDS", "settle_code_run", "submit_code_run"]
