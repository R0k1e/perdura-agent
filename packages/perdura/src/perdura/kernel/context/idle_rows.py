"""Whether a Context has anything to do, asked of its rows.

An owner is what runs a Context: its code, its Inferences, its timers and its
sends. A Context in which nothing runs, waits or is due needs none. Every row
that asks for an owner is one an owner has not finished with, so the question
reads what is open and never what the Context did before.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.rows import (
    CODE_RUN,
    DELEGATION,
    INFERENCE,
    INPUT,
    OPERATION,
    PENDING_FIRING,
    SCHEDULE,
    SUBSCRIPTION,
    WORK_ITEM,
    context_of,
    latest,
)
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.rows import RowPage, RowReader, StoredKind
from pydantic import BaseModel

# What an owner has begun and not ended, or listens for.
_UNFINISHED: tuple[tuple[StoredKind[BaseModel], tuple[str, str] | None], ...] = (
    (INFERENCE, ("live", "1")),
    (CODE_RUN, None),
    (OPERATION, ("open", "1")),
    (PENDING_FIRING, None),
    (SCHEDULE, ("live", "1")),
    (SUBSCRIPTION, ("live", "1")),
    (WORK_ITEM, ("live", "1")),
    (DELEGATION, ("live", "1")),
)

# How the Inference ended that a control asks to go on.
_GOES_ON = {
    ContextControlAction.RESUME: InferencePhase.PAUSED,
    ContextControlAction.RETRY: InferencePhase.FAILED,
}


def work_at_hand(rows: RowReader, wakes: Callable[[InboxEntry], bool]) -> str | None:
    """What a Context needs an owner for, or None when it can go without.

    `wakes` says whether an input nobody claimed wakes the Agent.
    """

    context = context_of(rows)
    if context.lifecycle is ContextLifecycle.CLOSED:
        return None
    if context.lifecycle is not ContextLifecycle.OPEN:
        return "closing"
    for kind, lookup in _UNFINISHED:
        if rows.page(kind, RowPage(lookup=lookup, limit=1)):
            return kind.name
    if context.paused:
        # Nothing begins before a person resumes it.
        return None
    if any(wakes(entry) for entry in rows.where(INPUT, "unclaimed", "1")):
        return INPUT.name
    if _has_not_begun(rows, context):
        return "opening"
    if _control_waits(rows, context):
        return "control"
    return None


def _has_not_begun(rows: RowReader, context: ContextMetadata) -> bool:
    """Whether it was created to do something and no Inference ran yet."""

    if context.creation_message_id is None and (
        context.creation_requires_activation
        or context.layer is AgentRole.PERSONAL
        or not context.instructions.strip()
    ):
        return False
    return latest(rows, INFERENCE) is None


def _control_waits(rows: RowReader, context: ContextMetadata) -> bool:
    """Whether a person asked an Inference to go on and none has yet."""

    if context.control_action is None:
        return False
    ended = _GOES_ON.get(context.control_action)
    named = (
        rows.get(INFERENCE, str(context.control_inference_id)),
        *rows.where(INFERENCE, "legacy_run", str(context.control_execution_id)),
    )
    return ended is not None and any(
        inference is not None
        and inference.lifecycle is not None
        and inference.lifecycle.phase is ended
        and not rows.where(INFERENCE, "continues", str(inference.origin.operation_id))
        for inference in named
    )


__all__ = ["work_at_hand"]
