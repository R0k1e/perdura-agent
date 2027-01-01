"""Task-lifetime views and expiry over the Context object-rule collection."""

from __future__ import annotations

from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.rows import CODE_RUN_RECORD, INFERENCE, context_of
from perdura.kernel.messaging.rows import RowReader


def refusal_stands(rows: RowReader, card: PostedCommunicationMessage) -> bool:
    """Whether a refused card still answers for the work that asked.

    A refusal of a CodeRun's card lasts until that code settled and an
    Inference that could read its result has ended: the one that submitted it,
    or one admitted after it settled. Any other refusal is of a released Run
    and lasted until that Run ended.
    """

    if (
        isinstance(card.content, InteractionRequestContent)
        and card.content.subscription_id is not None
    ):
        return True
    record = (
        None
        if card.code_run_id is None
        else rows.get(CODE_RUN_RECORD, str(card.code_run_id))
    )
    if record is None:
        ended_at = context_of(rows).refusals_ended_at
        return ended_at is None or card.occurred_at > ended_at
    settled_at = record.settled_at
    if settled_at is None:
        return True
    return not any(
        _inference_ends_refusals(admission)
        and admission.lifecycle is not None
        and admission.lifecycle.settled_at is not None
        and admission.lifecycle.settled_at >= settled_at
        and (
            admission.origin.operation_id == record.inference_id
            or admission.admitted_at >= settled_at
        )
        for admission in rows.sound_where(INFERENCE, "ended_turn", "1")
    )


def _inference_ends_refusals(admission: InferenceAdmission) -> bool:
    """Whether this Inference's end also ends the refusals its work received.

    An Inference that succeeded or failed ends them; a cancelled one and a maintenance round end nothing.
    """

    lifecycle = admission.lifecycle
    return lifecycle is not None and lifecycle.phase in (
        InferencePhase.SUCCEEDED,
        InferencePhase.FAILED,
    )
