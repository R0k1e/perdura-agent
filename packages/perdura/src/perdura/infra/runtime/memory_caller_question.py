"""Whether who reads memory is still the execution it was admitted as."""

from __future__ import annotations

from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_memory_access import NativeMemoryCaller
from perdura.kernel.context.code_inference import inference_of_code
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE, OPERATION
from perdura.kernel.context.unread_configuration import configuration_digest
from perdura.kernel.inbox.claims import calling_code


def admitted_memory_caller(rows: ContextRows, caller: NativeMemoryCaller) -> ContextNow:
    """The Context of an Inference or a call that may read memory now."""

    now = context_now(rows)
    if now.record.permission_goal_epoch != caller.permission_goal_epoch:
        raise ContextAccessDenied("Memory caller belongs to another goal")
    if caller.inference is not None:
        _require_inference(rows, caller, caller.inference)
    if caller.operation_id is not None:
        _require_call(rows, caller)
    elif caller.inference is None:
        raise ContextAccessDenied("Memory caller has no admitted execution")
    return now


def _require_inference(
    rows: ContextRows, caller: NativeMemoryCaller, inference: InferenceAdmission
) -> None:
    held = rows.get(INFERENCE, str(inference.origin.operation_id))
    if (
        held is None
        or held.context_id != caller.context_id
        or held.permission_goal_epoch != caller.permission_goal_epoch
        or _as_admitted(held) != _as_admitted(inference)
        or configuration_digest(caller.configuration) != held.configuration_ref.sha256
    ):
        raise ContextAccessDenied("Memory caller does not match its admitted Inference")


def _as_admitted(inference: InferenceAdmission) -> InferenceAdmission:
    """What it was admitted with, without what changes while it runs."""

    return inference.model_copy(
        update={"lifecycle": None, "current_execution_skills": None}
    )


def _require_call(rows: ContextRows, caller: NativeMemoryCaller) -> None:
    operation = rows.get(OPERATION, str(caller.operation_id))
    claim = None if operation is None else calling_code(rows, operation)
    if claim is None or claim.claim_id != caller.claim_id:
        raise ContextAccessDenied("Memory caller does not match its CodeRun claim")
    sent = inference_of_code(rows, claim.code_run_id)
    if (None if sent is None else sent.origin) != (
        None if caller.inference is None else caller.inference.origin
    ):
        raise ContextAccessDenied("Memory caller has another originating Inference")


__all__ = ["admitted_memory_caller"]
