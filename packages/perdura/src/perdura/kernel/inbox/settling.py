"""Move the inputs whose consumer has ended out of the live Inbox.

An input stays live while it is unclaimed or its consumer may still act on
it. Once the consumer has ended it moves to the settled entries, which a
Context opens without; every read of ended inputs reads those.

When a consumer has ended:

- a Run recorded before native execution that read the input has ended
  when it has settled. One that failed or paused keeps its input until the
  Context first admits an Inference, because a recovery, a retry or a resume
  goes on with that input in the Inference it admits;
- a subscription or a routed copy has taken the input for good, but the
  next turn of the model is told who took it, so it ends once a turn that
  ended after it arrived has told it;
- code that awaited it has ended when the awaiting operation has settled
  and the CodeRun it ran in has too, so a settlement can still give back an
  answer its code never read;
- an Inference has ended when it ended and its CodeRuns have settled. One
  that failed or paused keeps its inputs until the Inference that goes on
  with them has ended too, because a retry, a resume or the next Inference
  reads them from there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import CONTINUABLE_RUN_PHASES, SETTLED_RUN_PHASES
from perdura.primitive.identities import OccurredAt, OperationId, RunId

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.inbox.models import InboxEntry

_TOLD_AFTER = frozenset((InputClaimKind.SUBSCRIPTION, InputClaimKind.ROUTED))


def settle_ended_inputs(state: ContextState) -> ContextState:
    """This state with every input whose consumer has ended settled."""

    claimed = tuple(entry for entry in state.inbox.entries if entry.claimed)
    if not claimed:
        return state
    told: list[OccurredAt | None] = []

    def last_turn_end() -> OccurredAt | None:
        if not told:
            told.append(_last_turn_end(state))
        return told[0]

    ended = frozenset(
        entry.message_id
        for entry in claimed
        if entry.claimed_by is not None
        and (
            _told(state, entry, last_turn_end())
            if entry.claimed_by.kind in _TOLD_AFTER
            else consumer_ended(state, entry.claimed_by)
        )
    )
    if not ended:
        return state
    return state.model_copy(update={"inbox": state.inbox.settle(ended)})


def consumer_ended(state: ContextState, claim: InputClaim) -> bool:
    """Whether the consumer that claimed an input can no longer act on it."""

    if claim.kind in _TOLD_AFTER:
        return True
    if claim.kind is InputClaimKind.RUN:
        position = legacy_runs.run_position(state, RunId(claim.consumer_id))
        if position is None:
            return True
        phase = legacy_runs.run_at(state, position).phase
        return phase in SETTLED_RUN_PHASES and (
            phase not in CONTINUABLE_RUN_PHASES or bool(state.code_runs.admissions)
        )
    if claim.kind is InputClaimKind.CODE:
        return _code_ended(state, OperationId(claim.consumer_id))
    return _inference_ended(state, OperationId(claim.consumer_id))


def _told(state: ContextState, entry: InboxEntry, last: OccurredAt | None) -> bool:
    """Whether a turn that ended after this input arrived told who took it."""

    posted = message_by_id(state.communication, entry.source_message_id)
    return posted is None or (
        last is not None and float(posted.occurred_at) <= float(last)
    )


def _last_turn_end(state: ContextState) -> OccurredAt | None:
    """When the latest turn of the model that is no Maintenance ended."""

    ends = [
        admission.lifecycle.settled_at
        for admission in state.code_runs.admissions
        if not admission.maintenance
        and admission.lifecycle is not None
        and admission.lifecycle.settled_at is not None
    ]
    ends.extend(
        run.transitioned_at
        for run in legacy_runs.retained_runs(state)
        if run.phase in SETTLED_RUN_PHASES
        and run.transitioned_at is not None
        and not is_idle_maintenance(run.invocation)
    )
    return max(ends, key=float, default=None)


def _code_ended(state: ContextState, operation_id: OperationId) -> bool:
    operation = state.operations.get(operation_id)
    if operation is None:
        return False
    if operation.phase is not OperationPhase.SETTLED or operation.outcome is None:
        return False
    origin = operation.origin
    return not (
        isinstance(origin, CodeRunOperationOrigin)
        and state.code_runs.running_claim(origin.claim_message_id) is not None
    )


def _inference_ended(state: ContextState, inference_id: OperationId) -> bool:
    code = state.code_runs
    admission = code.inference_admission(inference_id)
    if admission is None or admission.lifecycle is None:
        return False
    phase = admission.lifecycle.phase
    if phase is InferencePhase.QUEUED:
        return False
    if phase in {InferencePhase.FAILED, InferencePhase.PAUSED} and not (
        code.is_continued(inference_id)
        and all(
            _inference_ended(state, item.origin.operation_id)
            for item in code.admissions
            if item.continued_from == inference_id
        )
    ):
        return False
    return not any(
        submission.inference_origin is not None
        and submission.inference_origin.operation_id == inference_id
        for submission in code.pending
    )


__all__ = ["consumer_ended", "settle_ended_inputs"]
