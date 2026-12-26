"""The Commands that pause, resume, cancel, retry, title and instruct a Context.

Pausing, cancelling and new instructions end the Inference that is running in
the same transaction, so no later Command sees one without the other.
"""

from __future__ import annotations

from perdura.abi.context import (
    ContextControlAction,
    ContextLifecycle,
    ContextTitleSource,
)
from perdura.abi.notice.message import MessageSource
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeGoalRevision,
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.control import (
    CONTEXT_CONTROLLED,
    CONTROL_CONTEXT,
    ContextControlled,
    ControlContext,
)
from perdura.kernel.context.declaration_commands import open_context
from perdura.kernel.context.failed_inference import failed_inference
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    InferenceTerminated,
)
from perdura.kernel.context.inference_commands import active_inference, stop_inference
from perdura.kernel.context.lost_inferences import newest_inference
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
    ContextMetadataChanged,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.rows import INFERENCE, ContextTransaction
from perdura.kernel.inbox.claims import (
    end_old_news,
    goal_revision,
    receive_own_fact,
)
from perdura.kernel.inbox.damaged_inputs import answers_lost_input
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName, MessageId, OccurredAt


def change_metadata(tx: ContextTransaction, data: ChangeContextMetadata) -> None:
    """Retitle a Context, or replace its instructions and end what follows them."""

    context = open_context(tx, data.context_id)
    if data.expected_revision != context.revision:
        raise ContextCommandRefused("Context metadata revision is stale")
    revised = data.instructions is not None and (
        data.instructions != context.instructions
    )
    if data.title is None and not revised:
        raise ContextCommandRefused("Context instructions are unchanged")
    if data.title_source is ContextTitleSource.AUTO and context.title is not None:
        raise ContextCommandRefused("The Context already has a recorded title")
    updates: dict[str, object] = {"revision": context.revision + 1}
    if data.title is not None:
        updates |= {"title": data.title, "title_source": data.title_source}
    if revised:
        # A refusal answered work under the previous instructions.
        updates |= {
            "instructions": data.instructions,
            "refusals_ended_at": data.occurred_at,
        }
        tx.put(CodeGoalRevision(value=goal_revision(tx) + 1))
    changed = ContextMetadata.model_validate(
        context.model_copy(update=updates).model_dump()
    )
    tx.put(changed)
    tx.fact(
        data.message_id,
        CONTEXT_METADATA_CHANGED,
        ContextMetadataChanged(
            context_id=data.context_id,
            expected_revision=data.expected_revision,
            title=changed.title,
            title_source=changed.title_source,
            instructions=changed.instructions,
            previous_instructions=context.instructions if revised else None,
        ),
        at=data.occurred_at,
        source=data.source,
    )
    if revised:
        # What code of the earlier instructions reported is over with them.
        end_old_news(
            tx, lambda entry: entry.name in {CODE_RUN_SETTLED, CODE_RUN_STILL_RUNNING}
        )
        receive_own_fact(tx)
        _stop_active(
            tx,
            active_inference(tx),
            InferencePhase.CANCELLED,
            caused_by=data.message_id,
            at=data.occurred_at,
            source=data.source,
        )


def control_context(tx: ContextTransaction, data: ControlContext) -> None:
    context, action = tx.context, data.action
    if (
        data.context_id != context.context_id
        or context.lifecycle is not ContextLifecycle.OPEN
    ):
        raise ContextCommandRefused("Only an open Context can be controlled")
    if data.expected_revision not in {None, context.control_revision}:
        raise ContextCommandRefused("Context control revision is stale")
    if action is ContextControlAction.RESUME and not context.paused:
        raise ContextCommandRefused("Only a paused Context can resume")
    active = active_inference(tx)
    if action is ContextControlAction.RETRY:
        target = _failed_inference(tx, context, active)
    elif active is None and action is ContextControlAction.RESUME:
        target = _paused_inference(tx, context)
    else:
        target = active
    inference_id = None if target is None else target.origin.operation_id
    revision = context.control_revision + 1
    updates: dict[str, object] = {
        "control_action": action,
        "control_execution_id": None,
        "control_inference_id": inference_id,
        "control_message_id": data.message_id,
        "control_occurred_at": data.occurred_at,
        "control_revision": revision,
    }
    if action is ContextControlAction.CANCEL:
        updates["last_cancel_revision"] = revision
        updates["last_cancelled_at"] = data.occurred_at
    if action in {ContextControlAction.PAUSE, ContextControlAction.RESUME}:
        updates["paused"] = action is ContextControlAction.PAUSE
    tx.put(context.model_copy(update=updates))
    tx.fact(
        data.message_id,
        CONTEXT_CONTROLLED,
        ContextControlled(
            context_id=data.context_id,
            expected_revision=context.control_revision,
            action=action,
            inference_id=inference_id,
        ),
        at=data.occurred_at,
        source=data.source,
    )
    if action in {ContextControlAction.PAUSE, ContextControlAction.CANCEL}:
        # A later control must not supersede this end before the execution
        # supervisor sees it.
        _stop_active(
            tx,
            active,
            InferencePhase.PAUSED
            if action is ContextControlAction.PAUSE
            else InferencePhase.CANCELLED,
            caused_by=data.message_id,
            at=data.occurred_at,
            source=data.source,
        )


def _stop_active(
    tx: ContextTransaction,
    active: InferenceAdmission | None,
    phase: InferencePhase,
    *,
    caused_by: MessageId,
    at: OccurredAt,
    source: MessageSource,
) -> None:
    if active is None:
        return
    stop_inference(
        tx,
        active,
        InferenceTerminated(
            context_id=active.context_id,
            inference_id=active.origin.operation_id,
            phase=phase,
        ),
        fact_id=derive_message_id(
            derive_downstream_command_id(caused_by, TERMINATE_INFERENCE), 0
        ),
        at=at,
        source=source,
    )


def _failed_inference(
    tx: ContextTransaction, context: ContextMetadata, active: InferenceAdmission | None
) -> InferenceAdmission:
    """The failed Inference Try again goes on with: the Context's latest one."""

    if active is not None:
        raise ContextCommandRefused("The Context is already working")
    if context.paused:
        raise ContextCommandRefused("A paused Context resumes instead")
    failed = failed_inference(tx)
    if isinstance(newest_inference(tx), StoredRowInvalid):
        raise ContextCommandRefused(
            "The latest work cannot be tried again: its stored row is damaged. Write "
            "a new message instead"
        )
    if failed is None:
        raise ContextCommandRefused("Only a Context whose latest work failed retries")
    if answers_lost_input(tx, failed):
        raise ContextCommandRefused(
            "The failed work cannot be tried again: the stored row of the input it "
            "answers is damaged. Write a new message instead"
        )
    return failed


def _paused_inference(
    tx: ContextTransaction, context: ContextMetadata
) -> InferenceAdmission | None:
    """The Inference the pause ended, which Resume goes on with.

    None when its row is damaged: the next one answers what it had taken.
    """

    if context.control_inference_id is not None:
        held = tx.sound_row(INFERENCE, str(context.control_inference_id))
    elif context.control_execution_id is not None:
        # Paused as a Run, before native execution.
        named = tx.sound_where(
            INFERENCE, "legacy_run", str(context.control_execution_id)
        )
        held = next(iter(named), None)
    else:
        return None
    return (
        held
        if held is not None
        and held.lifecycle is not None
        and held.lifecycle.phase is InferencePhase.PAUSED
        else None
    )


CONTROL_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    CHANGE_CONTEXT_METADATA: row_command(ChangeContextMetadata, change_metadata),
    CONTROL_CONTEXT: row_command(ControlContext, control_context),
}


__all__ = ["CONTROL_COMMANDS"]
