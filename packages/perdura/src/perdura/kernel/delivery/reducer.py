"""Deterministic state reducer for durable provider delivery facts."""

from __future__ import annotations

from typing import TypedDict

from perdura.kernel.communication.messages import (
    DeliveryRequested,
    delivery_provider_name,
)
from perdura.kernel.delivery.messages import (
    DeliveryAbandoned,
    DeliveryAttempted,
    DeliveryFailed,
    DeliverySucceeded,
)
from perdura.kernel.delivery.models import (
    CircuitBreakerPhase,
    CircuitBreakerRecord,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
)
from perdura.primitive.identities import DeliveryId
from transitions import Machine


class DeliveryTransitionError(ValueError):
    """A delivery fact or command violates the durable state machine."""


class _DeliveryTransition(TypedDict):
    trigger: str
    source: DeliveryPhase
    dest: DeliveryPhase


_DELIVERY_TRANSITIONS: tuple[_DeliveryTransition, ...] = (
    {
        "trigger": "attempt",
        "source": DeliveryPhase.PENDING,
        "dest": DeliveryPhase.ATTEMPTING,
    },
    {
        "trigger": "attempt",
        "source": DeliveryPhase.RETRY_WAIT,
        "dest": DeliveryPhase.ATTEMPTING,
    },
    {
        "trigger": "succeed",
        "source": DeliveryPhase.ATTEMPTING,
        "dest": DeliveryPhase.SUCCEEDED,
    },
    {
        "trigger": "fail",
        "source": DeliveryPhase.ATTEMPTING,
        "dest": DeliveryPhase.RETRY_WAIT,
    },
    {
        "trigger": "abandon",
        "source": DeliveryPhase.RETRY_WAIT,
        "dest": DeliveryPhase.ABANDONED,
    },
)


def _build_delivery_machine() -> Machine:
    machine = Machine(
        model=None,
        states=[phase.value for phase in DeliveryPhase],
        initial=DeliveryPhase.PENDING.value,
        ignore_invalid_triggers=False,
        auto_transitions=False,
    )
    for transition in _DELIVERY_TRANSITIONS:
        machine.add_transition(
            transition["trigger"],
            transition["source"].value,
            transition["dest"].value,
        )
    return machine


_DELIVERY_MACHINE = _build_delivery_machine()


class _CircuitBreakerTransition(TypedDict):
    trigger: str
    source: CircuitBreakerPhase
    dest: CircuitBreakerPhase


_CIRCUIT_BREAKER_TRANSITIONS: tuple[_CircuitBreakerTransition, ...] = (
    {
        "trigger": "attempt",
        "source": CircuitBreakerPhase.CLOSED,
        "dest": CircuitBreakerPhase.CLOSED,
    },
    {
        "trigger": "attempt",
        "source": CircuitBreakerPhase.OPEN,
        "dest": CircuitBreakerPhase.HALF_OPEN,
    },
    {
        "trigger": "succeed",
        "source": CircuitBreakerPhase.CLOSED,
        "dest": CircuitBreakerPhase.CLOSED,
    },
    {
        "trigger": "succeed",
        "source": CircuitBreakerPhase.HALF_OPEN,
        "dest": CircuitBreakerPhase.CLOSED,
    },
    {
        "trigger": "fail",
        "source": CircuitBreakerPhase.CLOSED,
        "dest": CircuitBreakerPhase.CLOSED,
    },
    {
        "trigger": "fail",
        "source": CircuitBreakerPhase.CLOSED,
        "dest": CircuitBreakerPhase.OPEN,
    },
    {
        "trigger": "fail",
        "source": CircuitBreakerPhase.HALF_OPEN,
        "dest": CircuitBreakerPhase.OPEN,
    },
)


def _build_circuit_breaker_machine() -> Machine:
    machine = Machine(
        model=None,
        states=[phase.value for phase in CircuitBreakerPhase],
        initial=CircuitBreakerPhase.CLOSED.value,
        ignore_invalid_triggers=False,
        auto_transitions=False,
    )
    for transition in _CIRCUIT_BREAKER_TRANSITIONS:
        machine.add_transition(
            transition["trigger"],
            transition["source"].value,
            transition["dest"].value,
        )
    return machine


_CIRCUIT_BREAKER_MACHINE = _build_circuit_breaker_machine()


def _next_phase(phase: DeliveryPhase, *, trigger: str) -> DeliveryPhase:
    transitions = _DELIVERY_MACHINE.get_transitions(
        trigger=trigger,
        source=phase.value,
    )
    if len(transitions) != 1:
        raise DeliveryTransitionError(
            f"delivery transition is illegal; phase={phase.value!r} trigger={trigger!r}"
        )
    return DeliveryPhase(transitions[0].dest)


def reduce_delivery_requested(
    state: DeliveryState,
    payload: DeliveryRequested,
) -> DeliveryState:
    if state.get(payload.delivery_id) is not None:
        raise DeliveryTransitionError(
            "reduce_delivery_requested: delivery already exists; "
            f"delivery_id={payload.delivery_id!r}"
        )
    record = DeliveryRecord(
        delivery_id=payload.delivery_id,
        message_id=payload.message_id,
        endpoint_id=payload.endpoint_id,
        provider_target=payload.provider_target,
    )
    records = tuple(
        sorted((*state.deliveries, record), key=lambda item: str(item.delivery_id))
    )
    return DeliveryState(
        deliveries=records,
        circuit_breakers=state.circuit_breakers,
    )


def reduce_delivery_attempted(
    state: DeliveryState,
    payload: DeliveryAttempted,
) -> DeliveryState:
    record = state.require(payload.delivery_id)
    phase = _next_phase(record.phase, trigger="attempt")
    expected = record.completed_attempts + 1
    if payload.attempt != expected:
        raise DeliveryTransitionError(
            "reduce_delivery_attempted: expected next attempt ordinal; "
            f"delivery_id={payload.delivery_id!r} expected={expected!r} "
            f"actual={payload.attempt!r}"
        )
    replacement = record.model_copy(
        update={
            "phase": phase,
            "active_attempt": payload.attempt,
        }
    )
    delivery_state = _replace(state, replacement)
    return _replace_circuit_breaker(
        delivery_state,
        record,
        payload.circuit_breaker,
        trigger="attempt",
    )


def reduce_delivery_succeeded(
    state: DeliveryState,
    payload: DeliverySucceeded,
) -> DeliveryState:
    record = _require_active_attempt(state, payload.delivery_id)
    phase = _next_phase(record.phase, trigger="succeed")
    replacement = record.model_copy(
        update={
            "phase": phase,
            "completed_attempts": record.completed_attempts + 1,
            "active_attempt": None,
            "provider_receipt": payload.provider_receipt,
        }
    )
    delivery_state = _replace(state, replacement)
    return _replace_circuit_breaker(
        delivery_state,
        record,
        payload.circuit_breaker,
        trigger="succeed",
    )


def reduce_delivery_failed(
    state: DeliveryState,
    payload: DeliveryFailed,
) -> DeliveryState:
    record = _require_active_attempt(state, payload.delivery_id)
    phase = _next_phase(record.phase, trigger="fail")
    replacement = record.model_copy(
        update={
            "phase": phase,
            "completed_attempts": record.completed_attempts + 1,
            "active_attempt": None,
            "last_error": payload.error,
        }
    )
    delivery_state = _replace(state, replacement)
    return _replace_circuit_breaker(
        delivery_state,
        record,
        payload.circuit_breaker,
        trigger="fail",
    )


def reduce_delivery_abandoned(
    state: DeliveryState,
    payload: DeliveryAbandoned,
) -> DeliveryState:
    record = state.require(payload.delivery_id)
    phase = _next_phase(record.phase, trigger="abandon")
    replacement = record.model_copy(
        update={
            "phase": phase,
            "abandon_reason": payload.reason,
        }
    )
    return _replace(state, replacement)


def _require_active_attempt(
    state: DeliveryState,
    delivery_id: DeliveryId,
) -> DeliveryRecord:
    record = next(
        (item for item in state.deliveries if item.delivery_id == delivery_id),
        None,
    )
    if record is None:
        raise KeyError(
            f"delivery reducer: delivery does not exist; delivery_id={delivery_id!r}"
        )
    if record.phase is not DeliveryPhase.ATTEMPTING or record.active_attempt is None:
        raise DeliveryTransitionError(
            "delivery reducer: expected exactly one active attempt; "
            f"delivery_id={delivery_id!r} phase={record.phase.value!r} "
            f"active_attempt={record.active_attempt!r}"
        )
    return record


def _replace(state: DeliveryState, replacement: DeliveryRecord) -> DeliveryState:
    return DeliveryState(
        deliveries=tuple(
            replacement if item.delivery_id == replacement.delivery_id else item
            for item in state.deliveries
        ),
        circuit_breakers=state.circuit_breakers,
    )


def _replace_circuit_breaker(
    state: DeliveryState,
    delivery: DeliveryRecord,
    replacement: CircuitBreakerRecord,
    *,
    trigger: str,
) -> DeliveryState:
    provider = delivery_provider_name(delivery.provider_target)
    if replacement.provider != provider:
        raise DeliveryTransitionError(
            "delivery circuit breaker provider does not match delivery target; "
            f"delivery_id={delivery.delivery_id!r} provider={provider!r} "
            f"breaker_provider={replacement.provider!r}"
        )
    current = state.circuit_breaker(provider)
    transitions = _CIRCUIT_BREAKER_MACHINE.get_transitions(
        trigger=trigger,
        source=current.phase.value,
        dest=replacement.phase.value,
    )
    if len(transitions) != 1:
        raise DeliveryTransitionError(
            "circuit breaker transition is illegal; "
            f"provider={provider!r} phase={current.phase.value!r} "
            f"trigger={trigger!r} destination={replacement.phase.value!r}"
        )
    retained = tuple(
        breaker for breaker in state.circuit_breakers if breaker.provider != provider
    )
    return DeliveryState(
        deliveries=state.deliveries,
        circuit_breakers=tuple(
            sorted((*retained, replacement), key=lambda breaker: breaker.provider)
        ),
    )


__all__ = [
    "DeliveryTransitionError",
    "reduce_delivery_abandoned",
    "reduce_delivery_attempted",
    "reduce_delivery_failed",
    "reduce_delivery_requested",
    "reduce_delivery_succeeded",
]
