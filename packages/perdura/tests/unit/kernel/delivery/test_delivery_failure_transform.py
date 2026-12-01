import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    DeliveryModelDisclosureBinding,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_FAILED,
    DeliveryAbandoned,
    DeliveryFailed,
)
from perdura.kernel.delivery.models import (
    CircuitBreakerRecord,
    DeliveryAbandonReason,
    DeliveryError,
)
from perdura.kernel.delivery.transform import (
    UNCERTAIN_DELIVERY_NOTE,
    project_delivery_failure,
)
from perdura.primitive.identities import (
    DeliveryId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel


def _message(message_id: str, name: MessageName, data: BaseModel) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("delivery-transform-test"),
            ),
            at=OccurredAt(10.0),
        ),
        data=data,
    )


@pytest.mark.parametrize("abandoned", (False, True))
def test_model_approval_delivery_failure_keeps_provider_echo_operator_only(
    abandoned: bool,
) -> None:
    delivery_id = DeliveryId("private-model-delivery")
    private_card = "https://private.example/endpoint private_secret_reference private_provider_args"
    error = DeliveryError(
        category=DeliveryErrorCategory.PROVIDER_REJECTION,
        detail=private_card,
        possibly_delivered=True,
    )
    payload = (
        DeliveryAbandoned(
            delivery_id=delivery_id,
            message_id=MessageId("private-model-message"),
            reason=DeliveryAbandonReason.TERMINAL_FAILURE,
            error=error,
            subject=private_card,
        )
        if abandoned
        else DeliveryFailed(
            delivery_id=delivery_id,
            error=error,
            circuit_breaker=CircuitBreakerRecord(provider="telegram"),
        )
    )
    message = _message(
        "model-provider-echo",
        DELIVERY_ABANDONED if abandoned else DELIVERY_FAILED,
        payload,
    )
    context = AgentViewContext(
        delivery_model_disclosures=(
            DeliveryModelDisclosureBinding(
                delivery_id=delivery_id, model_id="selected-model"
            ),
        )
    )
    visible = project_delivery_failure(message, context)
    assert visible.data == {
        "model_id": "selected-model",
        "error": {"category": error.category.value, "possibly_delivered": True},
    }
    assert private_card in message.model_dump_json()
    assert "private.example" not in str(visible.data)
    assert "private_secret_reference" not in str(visible.data)
    assert "private_provider_args" not in str(visible.data)
    assert message.data == payload


def test_delivery_failed_keeps_its_existing_full_fidelity_projection() -> None:
    """communication.delivery_failed is now NoTaskAudience (MBX-013): only the
    Job-scope Glance/Dashboard reads this shape, so it stays unchanged."""

    delivery_id = DeliveryId("delivery-1")
    failed_payload = DeliveryFailed(
        delivery_id=delivery_id,
        error=DeliveryError(
            category=DeliveryErrorCategory.PROVIDER_REJECTION,
            detail="Provider rejected the card",
        ),
        circuit_breaker=CircuitBreakerRecord(provider="feishu"),
    )
    message = _message("failed-1", DELIVERY_FAILED, failed_payload)

    projection = project_delivery_failure(message, AgentViewContext())

    # IDENTIFIER-POLICY-003: the visible field set is the canonical payload's
    # minus the Host's own retry-bookkeeping identity, which no reader takes.
    assert set(projection.data) == set(failed_payload.model_dump(mode="json")) - {
        "delivery_id"
    }
    assert projection.data["error"] == {
        "category": "provider_rejection",
        "detail": "Provider rejected the card",
        "possibly_delivered": False,
    }


def test_delivery_abandoned_projects_the_subject_and_plain_error_sentence() -> None:
    """MBX-004/MBX-013: no delivery_id, no circuit-breaker fields, no raw
    `reason` enum or `error.category` -- only what was sent and why it
    stopped, in plain words."""

    delivery_id = DeliveryId("delivery-1")
    abandoned_payload = DeliveryAbandoned(
        delivery_id=delivery_id,
        message_id=MessageId("sent-message"),
        reason=DeliveryAbandonReason.TERMINAL_FAILURE,
        error=DeliveryError(
            category=DeliveryErrorCategory.AUTHENTICATION,
            detail="the connected account rejected the credential",
        ),
        subject="Quarterly report",
    )
    message = _message("abandoned-1", DELIVERY_ABANDONED, abandoned_payload)

    projection = project_delivery_failure(message, AgentViewContext())

    assert projection.data == {
        "message_id": "sent-message",
        "subject": "Quarterly report",
        "error_detail": "the connected account rejected the credential",
        "outcome_note": None,
    }


def test_delivery_abandoned_projects_no_subject_when_none_is_available() -> None:
    abandoned_payload = DeliveryAbandoned(
        delivery_id=DeliveryId("delivery-2"),
        message_id=MessageId("sent-message"),
        reason=DeliveryAbandonReason.EXHAUSTED,
        error=DeliveryError(
            category=DeliveryErrorCategory.TIMEOUT,
            detail="the provider never acknowledged the attempt",
        ),
    )
    message = _message("abandoned-2", DELIVERY_ABANDONED, abandoned_payload)

    projection = project_delivery_failure(message, AgentViewContext())

    assert projection.data == {
        "message_id": "sent-message",
        "subject": None,
        "error_detail": "the provider never acknowledged the attempt",
        "outcome_note": None,
    }


def test_possibly_delivered_abandonment_tells_the_task_to_check_first() -> None:
    abandoned_payload = DeliveryAbandoned(
        delivery_id=DeliveryId("delivery-3"),
        message_id=MessageId("sent-message"),
        reason=DeliveryAbandonReason.OUTCOME_UNKNOWN,
        error=DeliveryError(
            category=DeliveryErrorCategory.TIMEOUT,
            detail="the provider attempt timed out",
            possibly_delivered=True,
        ),
        subject="Quarterly report",
    )
    message = _message("abandoned-3", DELIVERY_ABANDONED, abandoned_payload)

    projection = project_delivery_failure(message, AgentViewContext())

    assert projection.data == {
        "message_id": "sent-message",
        "subject": "Quarterly report",
        "error_detail": "the provider attempt timed out",
        "outcome_note": UNCERTAIN_DELIVERY_NOTE,
    }
