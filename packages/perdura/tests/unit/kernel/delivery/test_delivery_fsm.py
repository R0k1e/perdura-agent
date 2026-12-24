from __future__ import annotations

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.im_delivery import prepared_im_delivery_binding
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.email import EmailDeliveryRoute, EmailExecutionOwner
from perdura.abi.plugin.gateway import GatewayProfileId, IMAccountPermissionIdentity
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.kernel.communication.messages import (
    DeliveryRequested,
    DeliveryTargetKind,
    EmailDeliveryTarget,
    ImDeliveryTarget,
)
from perdura.kernel.delivery.commands import (
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
    FireDeliveryRetry,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
    decide_fire_retry,
    decide_record_outcome,
    decide_start_attempt,
    derive_attempt_command_id,
)
from perdura.kernel.delivery.models import (
    CircuitBreakerPhase,
    CircuitBreakerRecord,
    DeliveryAbandonReason,
    DeliveryError,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
    ProviderReceipt,
)
from perdura.kernel.delivery.reducer import (
    DeliveryTransitionError,
    reduce_delivery_abandoned,
    reduce_delivery_attempted,
    reduce_delivery_failed,
    reduce_delivery_requested,
    reduce_delivery_succeeded,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
    ScheduleId,
)
from pydantic import ValidationError

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


def _requested_state() -> DeliveryState:
    return reduce_delivery_requested(
        DeliveryState(),
        DeliveryRequested(
            delivery_id=DeliveryId("delivery-1"),
            message_id=MessageId("message-1"),
            endpoint_id=EndpointId("im:slack:workspace:channel"),
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="slack",
                chat_id="channel",
                profile_id=GatewayProfileId("main"),
                profile_owner=IMProfileOwner.context(ContextId("delivery-context")),
                binding=prepared_im_delivery_binding(
                    owner=IMProfileOwner.context(ContextId("delivery-context")),
                    platform="slack",
                    name="main",
                    identity=IMAccountPermissionIdentity(
                        principal="synthetic-sdk-sender",
                        service="https://synthetic-im.example.test",
                    ),
                ),
            ),
        ),
    )


def _active_state() -> DeliveryState:
    state = _requested_state()
    attempted = decide_start_attempt(_start(1), state, _policy())
    return reduce_delivery_attempted(state, attempted)


def _policy(
    *,
    max_attempts: int = 2,
    backoff_seconds: tuple[float, ...] = (1.0,),
    breaker_failure_threshold: int = 5,
    breaker_open_seconds: float = 30.0,
) -> DeliveryPolicy:
    return DeliveryPolicy(
        timeout_seconds=5.0,
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
        bulkhead_max_concurrency=2,
        breaker_failure_threshold=breaker_failure_threshold,
        breaker_open_seconds=breaker_open_seconds,
    )


def _start(attempt: int) -> StartDeliveryAttempt:
    return StartDeliveryAttempt(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(attempt),
        message_id=MessageId(f"attempt-{attempt}"),
        occurred_at=OccurredAt(float(attempt)),
    )


def _outcome(
    outcome: AcknowledgedDeliveryOutcome | FailedDeliveryOutcome,
    *,
    port_supports_idempotency: bool = False,
) -> RecordDeliveryOutcome:
    return RecordDeliveryOutcome(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(1),
        outcome=outcome,
        port_supports_idempotency=port_supports_idempotency,
        outcome_message_id=MessageId("outcome-1"),
        companion_message_id=(
            None
            if isinstance(outcome, AcknowledgedDeliveryOutcome)
            else MessageId("companion-1")
        ),
        retry_schedule_id=None,
        occurred_at=OccurredAt(2.0),
    )


def _fire(attempt: int) -> FireDeliveryRetry:
    return FireDeliveryRetry(
        delivery_id=DeliveryId("delivery-1"),
        attempt=AttemptOrdinal(attempt),
        schedule_id=ScheduleId("schedule-1"),
        fired_at=OccurredAt(3.0),
        schedule_fired_message_id=MessageId("schedule-fired-1"),
        attempted_message_id=MessageId(f"attempt-{attempt}"),
    )


def _fire_at(attempt: int, fired_at: float) -> FireDeliveryRetry:
    return _fire(attempt).model_copy(update={"fired_at": OccurredAt(fired_at)})


def test_requested_fact_initializes_body_free_delivery_obligation() -> None:
    state = _requested_state()

    record = state.require(DeliveryId("delivery-1"))
    assert record.message_id == MessageId("message-1")
    assert record.phase is DeliveryPhase.PENDING


def test_attempt_fact_must_precede_driver_outcome() -> None:
    policy = DeliveryPolicy(
        timeout_seconds=5.0,
        max_attempts=2,
        backoff_seconds=(1.0,),
    )

    with pytest.raises(DeliveryTransitionError, match="active attempt"):
        decide_record_outcome(
            _outcome(
                AcknowledgedDeliveryOutcome(
                    receipt=ProviderReceipt(receipt_id="receipt-1")
                )
            ),
            _requested_state(),
            policy,
        )


def test_acknowledged_attempt_is_terminal_and_cannot_close_twice() -> None:
    state = _active_state()
    decision = decide_record_outcome(
        _outcome(
            AcknowledgedDeliveryOutcome(receipt=ProviderReceipt(receipt_id="receipt-1"))
        ),
        state,
        DeliveryPolicy(
            timeout_seconds=5.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )

    assert decision.retry_registration is None
    assert decision.abandoned is None
    assert decision.succeeded is not None
    succeeded = reduce_delivery_succeeded(state, decision.succeeded)
    assert succeeded.require(DeliveryId("delivery-1")).phase is DeliveryPhase.SUCCEEDED
    with pytest.raises(DeliveryTransitionError, match="active attempt"):
        reduce_delivery_succeeded(succeeded, decision.succeeded)


def test_retryable_failure_closes_attempt_and_registers_finite_retry() -> None:
    state = _active_state()
    decision = decide_record_outcome(
        _outcome(
            FailedDeliveryOutcome(
                error=DeliveryError(
                    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                    detail="provider offline",
                )
            )
        ),
        state,
        DeliveryPolicy(
            timeout_seconds=5.0,
            max_attempts=3,
            backoff_seconds=(1.5, 4.0),
        ),
    )

    assert decision.failed is not None
    assert decision.abandoned is None
    assert decision.retry_registration is not None
    assert decision.retry_registration.next_attempt == AttemptOrdinal(2)
    assert decision.retry_registration.delay_seconds == 1.5
    failed = reduce_delivery_failed(state, decision.failed)
    assert failed.require(DeliveryId("delivery-1")).phase is DeliveryPhase.RETRY_WAIT

    retry = decide_fire_retry(
        _fire(2),
        failed,
        _policy(max_attempts=3, backoff_seconds=(1.5, 4.0)),
    )
    active_retry = reduce_delivery_attempted(failed, retry.attempted)
    assert active_retry.require(DeliveryId("delivery-1")).active_attempt == 2


_EMAIL_POLICY = DeliveryPolicy(
    timeout_seconds=30.0,
    max_attempts=3,
    backoff_seconds=(2.0, 5.0),
)


@pytest.mark.parametrize(
    ("category", "possibly_delivered", "port_supports_idempotency"),
    (
        (DeliveryErrorCategory.TRANSPORT_UNAVAILABLE, False, False),
        (DeliveryErrorCategory.TIMEOUT, True, True),
        (DeliveryErrorCategory.TRANSPORT_UNAVAILABLE, True, True),
    ),
)
def test_resendable_failure_is_retried_by_the_port_policy(
    category: DeliveryErrorCategory,
    possibly_delivered: bool,
    port_supports_idempotency: bool,
) -> None:
    decision = decide_record_outcome(
        _outcome(
            FailedDeliveryOutcome(
                error=DeliveryError(
                    category=category,
                    detail="failed",
                    possibly_delivered=possibly_delivered,
                )
            ),
            port_supports_idempotency=port_supports_idempotency,
        ),
        _active_state(),
        _EMAIL_POLICY,
    )

    assert decision.abandoned is None
    assert decision.retry_registration is not None
    assert decision.retry_registration.next_attempt == AttemptOrdinal(2)
    assert decision.retry_registration.delay_seconds == 2.0


@pytest.mark.parametrize(
    "category",
    (DeliveryErrorCategory.TIMEOUT, DeliveryErrorCategory.TRANSPORT_UNAVAILABLE),
)
def test_possibly_delivered_failure_on_a_non_idempotent_port_is_not_resent(
    category: DeliveryErrorCategory,
) -> None:
    state = _active_state()
    decision = decide_record_outcome(
        _outcome(
            FailedDeliveryOutcome(
                error=DeliveryError(
                    category=category,
                    detail="cut off in flight",
                    possibly_delivered=True,
                )
            ),
            port_supports_idempotency=False,
        ),
        state,
        _EMAIL_POLICY,
    )

    assert decision.retry_registration is None
    assert decision.failed is not None
    assert decision.abandoned is not None
    assert decision.abandoned.reason is DeliveryAbandonReason.OUTCOME_UNKNOWN
    failed = reduce_delivery_failed(state, decision.failed)
    abandoned = reduce_delivery_abandoned(
        failed, decision.abandoned, at=OccurredAt(9.0)
    )
    assert abandoned.require(DeliveryId("delivery-1")).phase is DeliveryPhase.ABANDONED


def test_an_orphan_abandoned_before_the_outcome_unknown_reason_still_decodes() -> None:
    recorded = DeliveryRecord.model_validate(
        {
            "delivery_id": "delivery-1",
            "message_id": "message-1",
            "endpoint_id": "im:slack:workspace:channel",
            "provider_target": {
                "kind": "im",
                "provider": "slack",
                "chat_id": "channel",
                "profile_id": "main",
                "profile_owner": {"scope": "context", "owner_id": "delivery-context"},
                "binding": prepared_im_delivery_binding(
                    owner=IMProfileOwner.context(ContextId("delivery-context")),
                    platform="slack",
                    name="main",
                    identity=IMAccountPermissionIdentity(
                        principal="synthetic-sdk-sender",
                        service="https://synthetic-im.example.test",
                    ),
                ).model_dump(mode="json"),
            },
            "phase": "abandoned",
            "completed_attempts": 1,
            "last_error": {
                "category": "policy",
                "detail": "orphaned provider attempt has unknown outcome",
            },
            "abandon_reason": "terminal_failure",
        }
    )

    assert recorded.last_error is not None
    assert recorded.last_error.category is DeliveryErrorCategory.POLICY
    assert recorded.last_error.possibly_delivered is False


@pytest.mark.parametrize(
    ("category", "reason"),
    (
        (DeliveryErrorCategory.AUTHENTICATION, DeliveryAbandonReason.TERMINAL_FAILURE),
        (
            DeliveryErrorCategory.PROVIDER_REJECTION,
            DeliveryAbandonReason.TERMINAL_FAILURE,
        ),
        (DeliveryErrorCategory.TIMEOUT, DeliveryAbandonReason.EXHAUSTED),
    ),
)
def test_terminal_or_exhausted_failure_is_abandoned(
    category: DeliveryErrorCategory,
    reason: DeliveryAbandonReason,
) -> None:
    state = _active_state()
    decision = decide_record_outcome(
        _outcome(
            FailedDeliveryOutcome(
                error=DeliveryError(category=category, detail="failed")
            )
        ),
        state,
        DeliveryPolicy(
            timeout_seconds=5.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )

    assert decision.retry_registration is None
    assert decision.failed is not None
    assert decision.abandoned is not None
    assert decision.abandoned.reason is reason
    failed = reduce_delivery_failed(state, decision.failed)
    abandoned = reduce_delivery_abandoned(
        failed, decision.abandoned, at=OccurredAt(9.0)
    )
    assert abandoned.require(DeliveryId("delivery-1")).phase is DeliveryPhase.ABANDONED


def test_abandonment_carries_the_last_error_and_no_subject_for_im() -> None:
    """MBX-013: an IM target's own record carries no content-identifying
    field, so `subject` is honestly `None` rather than a fabricated title."""

    state = _active_state()
    error = DeliveryError(
        category=DeliveryErrorCategory.AUTHENTICATION, detail="bad token"
    )
    decision = decide_record_outcome(
        _outcome(FailedDeliveryOutcome(error=error)),
        state,
        DeliveryPolicy(timeout_seconds=5.0, max_attempts=1, backoff_seconds=()),
    )

    assert decision.abandoned is not None
    assert decision.abandoned.error == error
    assert decision.abandoned.subject is None


def test_abandonment_carries_the_email_targets_own_subject() -> None:
    """MBX-013: EmailDeliveryTarget already carries a real subject field on
    the delivery's own record; the abandonment states it as what was being
    sent, with no new plumbing beyond reading the record it already has."""

    state = reduce_delivery_requested(
        DeliveryState(),
        DeliveryRequested(
            delivery_id=DeliveryId("delivery-1"),
            message_id=MessageId("message-1"),
            endpoint_id=EndpointId("email:reader@example.com"),
            provider_target=EmailDeliveryTarget(
                account=email_delivery_account("sender@example.test"),
                credential_selection=email_delivery_credentials(
                    email_delivery_account("sender@example.test")
                ),
                kind=DeliveryTargetKind.EMAIL,
                route=EmailDeliveryRoute(
                    owner=IMProfileOwner.instance(),
                    name="main",
                    execution=_EMAIL_EXECUTION_OWNER,
                ),
                subject="Quarterly report",
                to_endpoint_ids=(EndpointId("email:reader@example.com"),),
            ),
        ),
    )
    attempted = decide_start_attempt(_start(1), state, _policy())
    active = reduce_delivery_attempted(state, attempted)
    error = DeliveryError(category=DeliveryErrorCategory.VALIDATION, detail="rejected")
    decision = decide_record_outcome(
        _outcome(FailedDeliveryOutcome(error=error)),
        active,
        DeliveryPolicy(timeout_seconds=5.0, max_attempts=1, backoff_seconds=()),
    )

    assert decision.abandoned is not None
    assert decision.abandoned.subject == "Quarterly report"
    assert decision.abandoned.error == error


def test_delivery_policy_is_finite_and_fully_specifies_backoff() -> None:
    with pytest.raises(ValidationError, match="backoff_seconds"):
        DeliveryPolicy(
            timeout_seconds=5.0,
            max_attempts=3,
            backoff_seconds=(1.0,),
        )
    with pytest.raises(ValidationError, match="finite"):
        DeliveryPolicy(
            timeout_seconds=float("inf"),
            max_attempts=1,
            backoff_seconds=(),
        )


@given(st.integers(min_value=1, max_value=100))
def test_attempt_command_identity_is_stable_and_ordinal_specific(attempt: int) -> None:
    delivery_id = DeliveryId("delivery-1")
    ordinal = AttemptOrdinal(attempt)

    command_id = derive_attempt_command_id(delivery_id, ordinal)

    assert command_id == derive_attempt_command_id(delivery_id, ordinal)
    assert command_id != derive_attempt_command_id(
        delivery_id, AttemptOrdinal(attempt + 1)
    )


def test_retry_attempt_cannot_skip_or_reuse_an_ordinal() -> None:
    state = _active_state()
    failed = reduce_delivery_failed(
        state,
        decide_record_outcome(
            _outcome(
                FailedDeliveryOutcome(
                    error=DeliveryError(
                        category=DeliveryErrorCategory.TIMEOUT,
                        detail="timed out",
                    )
                )
            ),
            state,
            DeliveryPolicy(
                timeout_seconds=5.0,
                max_attempts=2,
                backoff_seconds=(1.0,),
            ),
        ).failed,
    )

    with pytest.raises(DeliveryTransitionError, match="next attempt"):
        decide_fire_retry(
            _fire(3),
            failed,
            _policy(),
        )
    with pytest.raises(DeliveryTransitionError, match="initial attempt"):
        decide_start_attempt(
            _start(2),
            _requested_state(),
            _policy(),
        )


def test_breaker_state_survives_later_delivery_requests() -> None:
    breaker = CircuitBreakerRecord(
        provider="slack",
        phase=CircuitBreakerPhase.OPEN,
        consecutive_failures=3,
        opened_at=OccurredAt(8.0),
    )
    state = DeliveryState(circuit_breakers=(breaker,))

    requested = reduce_delivery_requested(
        state,
        DeliveryRequested(
            delivery_id=DeliveryId("delivery-2"),
            message_id=MessageId("message-2"),
            endpoint_id=EndpointId("im:slack:workspace:other"),
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="slack",
                chat_id="other",
                profile_id=GatewayProfileId("main"),
                profile_owner=IMProfileOwner.context(ContextId("delivery-context")),
                binding=prepared_im_delivery_binding(
                    owner=IMProfileOwner.context(ContextId("delivery-context")),
                    platform="slack",
                    name="main",
                    identity=IMAccountPermissionIdentity(
                        principal="synthetic-sdk-sender",
                        service="https://synthetic-im.example.test",
                    ),
                ),
            ),
        ),
    )

    assert requested.circuit_breakers == (breaker,)


@given(
    st.lists(
        st.from_regex(r"[a-z]{1,8}", fullmatch=True),
        unique=True,
        max_size=8,
    )
)
def test_delivery_request_preserves_every_existing_provider_breaker(
    providers: list[str],
) -> None:
    breakers = tuple(
        CircuitBreakerRecord(provider=provider) for provider in sorted(providers)
    )
    state = DeliveryState(circuit_breakers=breakers)

    requested = reduce_delivery_requested(
        state,
        DeliveryRequested(
            delivery_id=DeliveryId("delivery-property"),
            message_id=MessageId("message-property"),
            endpoint_id=EndpointId("im:slack:workspace:property"),
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="slack",
                chat_id="property",
                profile_id=GatewayProfileId("main"),
                profile_owner=IMProfileOwner.context(ContextId("delivery-context")),
                binding=prepared_im_delivery_binding(
                    owner=IMProfileOwner.context(ContextId("delivery-context")),
                    platform="slack",
                    name="main",
                    identity=IMAccountPermissionIdentity(
                        principal="synthetic-sdk-sender",
                        service="https://synthetic-im.example.test",
                    ),
                ),
            ),
        ),
    )

    assert requested.circuit_breakers == breakers


def test_breaker_open_half_open_and_close_are_durable_legal_transitions() -> None:
    policy = _policy(
        max_attempts=2,
        backoff_seconds=(1.0,),
        breaker_failure_threshold=1,
        breaker_open_seconds=10.0,
    )
    active = _active_state()
    failure_command = _outcome(
        FailedDeliveryOutcome(
            error=DeliveryError(
                category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                detail="provider offline",
            )
        )
    )
    decision = decide_record_outcome(failure_command, active, policy)
    if decision.failed is None or decision.retry_registration is None:
        raise AssertionError("retryable threshold failure must open and retry")
    retry_wait = reduce_delivery_failed(active, decision.failed)
    retry_wait = DeliveryState.model_validate_json(retry_wait.model_dump_json())
    breaker = retry_wait.circuit_breaker("slack")
    assert breaker.phase is CircuitBreakerPhase.OPEN
    assert breaker.opened_at == OccurredAt(2.0)
    assert decision.retry_registration.delay_seconds == 10.0

    with pytest.raises(DeliveryTransitionError, match="breaker rejects"):
        decide_fire_retry(_fire_at(2, 11.0), retry_wait, policy)

    probe = decide_fire_retry(_fire_at(2, 12.0), retry_wait, policy).attempted
    probing = reduce_delivery_attempted(retry_wait, probe)
    assert probing.circuit_breaker("slack").phase is CircuitBreakerPhase.HALF_OPEN
    success = decide_record_outcome(
        _outcome(
            AcknowledgedDeliveryOutcome(
                receipt=ProviderReceipt(receipt_id="probe-receipt")
            )
        ).model_copy(update={"attempt": AttemptOrdinal(2)}),
        probing,
        policy,
    )
    if success.succeeded is None:
        raise AssertionError("successful probe must emit success")
    closed = reduce_delivery_succeeded(probing, success.succeeded)
    assert closed.circuit_breaker("slack").phase is CircuitBreakerPhase.CLOSED


@given(st.lists(st.integers(min_value=0, max_value=60), min_size=1, max_size=30))
def test_requests_keep_the_canonical_order_a_full_check_would_accept(
    numbers: list[int],
) -> None:
    template = _requested_state().require(DeliveryId("delivery-1"))
    state = DeliveryState()
    requested: set[DeliveryId] = set()
    for number in numbers:
        delivery_id = DeliveryId(f"delivery-{number}")
        payload = DeliveryRequested(
            delivery_id=delivery_id,
            message_id=MessageId(f"message-{number}"),
            endpoint_id=template.endpoint_id,
            provider_target=template.provider_target,
        )
        if delivery_id in requested:
            with pytest.raises(DeliveryTransitionError):
                reduce_delivery_requested(state, payload)
            continue
        state = reduce_delivery_requested(state, payload)
        requested.add(delivery_id)

    assert DeliveryState.model_validate(state.model_dump()) == state
    assert {record.delivery_id for record in state.deliveries} == requested
    replaced = state.with_replaced(
        state.deliveries[-1].model_copy(update={"message_id": MessageId("other")})
    )
    assert [record.delivery_id for record in replaced.deliveries] == [
        record.delivery_id for record in state.deliveries
    ]
    with pytest.raises(KeyError):
        state.with_replaced(template.model_copy(update={"delivery_id": "absent"}))
