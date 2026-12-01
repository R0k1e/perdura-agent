"""Closed requests for subscriptions and owned webhook endpoints."""

from perdura.abi.execution.run_owned_operations import EventOperation
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import (
    EventActionSpec,
    RuntimeEventSourceSpec,
    SubscriptionId,
    SubscriptionName,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.plugin.webhook import WebhookEndpointId, canonical_webhook_endpoint_id
from pydantic import BaseModel, ConfigDict, Field, field_validator


class EventRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EventRegisterRequest(EventRequest):
    source: RuntimeEventSourceSpec
    action: EventActionSpec
    name: SubscriptionName = None


class EventCancelRequest(EventRequest):
    subscription_id: SubscriptionId


class EventResumeRequest(EventRequest):
    subscription_id: SubscriptionId


class EventHistoryRequest(EventRequest):
    subscription_id: SubscriptionId
    limit: int = Field(default=50, gt=0)


class WebhookRegisterRequest(EventRequest):
    name: str = Field(min_length=1)
    verify: str = "hmac"
    secret: OpaqueSecretRef | None = None
    endpoint_id: WebhookEndpointId | None = None

    @field_validator("endpoint_id")
    @classmethod
    def safe_endpoint_id(
        cls, value: WebhookEndpointId | None
    ) -> WebhookEndpointId | None:
        return None if value is None else canonical_webhook_endpoint_id(value)


class WebhookRemoveRequest(EventRequest):
    endpoint_id: WebhookEndpointId


type EventOperationRequest = (
    EventRequest
    | EventRegisterRequest
    | EventCancelRequest
    | EventResumeRequest
    | EventHistoryRequest
    | WebhookRegisterRequest
    | WebhookRemoveRequest
)

_REQUEST_TYPES: dict[EventOperation, type[EventRequest]] = {
    EventOperation.REGISTER: EventRegisterRequest,
    EventOperation.CANCEL: EventCancelRequest,
    EventOperation.RESUME: EventResumeRequest,
    EventOperation.LIST: EventRequest,
    EventOperation.HISTORY: EventHistoryRequest,
    EventOperation.WEBHOOK_REGISTER: WebhookRegisterRequest,
    EventOperation.WEBHOOK_LIST: EventRequest,
    EventOperation.WEBHOOK_REMOVE: WebhookRemoveRequest,
}


def parse_event_request(
    operation: EventOperation, arguments: JsonObject
) -> EventRequest:
    return _REQUEST_TYPES[operation].model_validate(arguments)


def require_event_request(operation: EventOperation, request: EventRequest) -> None:
    if type(request) is not _REQUEST_TYPES[operation]:
        raise ValueError("Event operation does not match its typed request")
