"""Pure transitions-backed evolution of the durable operation aggregate."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallResult,
)
from perdura.primitive.identities import MessageId, OccurredAt
from transitions import Machine

# An operation that never began executing cannot have produced a value and
# cannot have left an effect in doubt, so those two outcomes are unreachable
# from REQUEST_COMMITTED. Reconciliation that proves otherwise must first
# record execution.
_SETTLEMENT_OUTCOMES_BY_PHASE: Mapping[OperationPhase, frozenset[OperationOutcome]] = {
    OperationPhase.REQUEST_COMMITTED: frozenset(
        {
            OperationOutcome.FAILED,
            OperationOutcome.TIMED_OUT,
            OperationOutcome.CANCELLED,
        }
    ),
    OperationPhase.EXECUTING: frozenset(OperationOutcome),
}

_REACHABLE_OUTCOMES = frozenset(
    outcome
    for outcomes in _SETTLEMENT_OUTCOMES_BY_PHASE.values()
    for outcome in outcomes
)

if _REACHABLE_OUTCOMES != frozenset(OperationOutcome):
    raise ValueError(
        "kernel.operation.lifecycle: every OperationOutcome must be reachable "
        "from at least one unsettled phase; "
        f"reachable={sorted(outcome.value for outcome in _REACHABLE_OUTCOMES)!r} "
        f"declared={sorted(outcome.value for outcome in OperationOutcome)!r}"
    )

_TRANSITIONS = tuple(
    {
        "trigger": f"to_{target.value}",
        "source": source.value,
        "dest": target.value,
    }
    for source, target in (
        (OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING),
        (OperationPhase.REQUEST_COMMITTED, OperationPhase.SETTLED),
        (OperationPhase.EXECUTING, OperationPhase.SETTLED),
        # An attempt that certainly had no effect waits for the next one.
        (OperationPhase.EXECUTING, OperationPhase.REQUEST_COMMITTED),
    )
)
_MACHINE = Machine(
    model=None,
    states=tuple(phase.value for phase in OperationPhase),
    transitions=_TRANSITIONS,
    initial=OperationPhase.REQUEST_COMMITTED.value,
    auto_transitions=False,
)

_SETTLING_PHASES = frozenset(
    OperationPhase(transition["source"])
    for transition in _TRANSITIONS
    if transition["dest"] == OperationPhase.SETTLED.value
)

if frozenset(_SETTLEMENT_OUTCOMES_BY_PHASE) != _SETTLING_PHASES:
    raise ValueError(
        "kernel.operation.lifecycle: _SETTLEMENT_OUTCOMES_BY_PHASE must name "
        "exactly the phases the machine can settle from; "
        f"mapped={sorted(phase.value for phase in _SETTLEMENT_OUTCOMES_BY_PHASE)!r} "
        f"declared={sorted(phase.value for phase in _SETTLING_PHASES)!r}"
    )


def transition_operation[Record: OperationRecord](
    operation: Record,
    target: OperationPhase,
    *,
    message_id: MessageId | None = None,
    occurred_at: OccurredAt | None = None,
    outcome: OperationOutcome | None = None,
    result: SyscallResult | None = None,
    error: SyscallError | None = None,
) -> Record:
    """Apply one legal transition, including exact settlement idempotency."""

    if operation.phase is OperationPhase.SETTLED and target is OperationPhase.SETTLED:
        requested = _updated(
            operation,
            {
                "outcome": outcome,
                "terminal_message_id": message_id,
                "terminal_at": occurred_at,
                "result": result,
                "error": error,
            },
        )
        if requested == operation:
            return operation
        raise ValueError(
            "operation.lifecycle.transition_operation: conflicting settlement; "
            f"operation_id={operation.operation_id!r} "
            f"context_id={operation.context_id!r} run_id={operation.run_id!r} origin={operation.origin!r} "
            f"previous_outcome={operation.outcome!r} "
            f"requested_outcome={outcome!r} deadline_at={operation.deadline_at!r}"
        )
    if not _MACHINE.get_transitions(
        source=operation.phase.value,
        dest=target.value,
    ):
        raise ValueError(
            "operation.lifecycle.transition_operation: illegal transition; "
            f"operation_id={operation.operation_id!r} "
            f"source={operation.phase.value!r} target={target.value!r}"
        )
    if target is not OperationPhase.SETTLED:
        return _updated(operation, {"phase": target})
    if outcome is None:
        raise ValueError(
            "operation.lifecycle.transition_operation: settlement requires an "
            f"outcome; operation_id={operation.operation_id!r} "
            f"source={operation.phase.value!r}"
        )
    admissible = _SETTLEMENT_OUTCOMES_BY_PHASE[operation.phase]
    if outcome not in admissible:
        raise ValueError(
            "operation.lifecycle.transition_operation: outcome is unreachable "
            f"from this phase; operation_id={operation.operation_id!r} "
            f"source={operation.phase.value!r} outcome={outcome.value!r} "
            f"admissible={sorted(item.value for item in admissible)!r}"
        )
    return _updated(
        operation,
        {
            "phase": target,
            "outcome": outcome,
            "terminal_message_id": message_id,
            "terminal_at": occurred_at,
            "result": result,
            "error": error,
        },
    )


def _updated[Record: OperationRecord](
    operation: Record,
    changes: dict[str, object],
) -> Record:
    payload = operation.model_dump(mode="python")
    payload.update(changes)
    return type(operation).model_validate(payload)


__all__ = ["transition_operation"]
