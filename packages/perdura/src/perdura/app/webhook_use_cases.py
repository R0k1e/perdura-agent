"""Message-native application boundary for inbound webhooks."""

from __future__ import annotations

from hashlib import sha256
from typing import Protocol

from perdura.abi.plugin.webhook import WebhookHeaders, WebhookIMSource, WebhookPayload
from perdura.app.application_boundary import (
    BoundaryAuthorization,
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    boundary_result,
)
from perdura.contracts.webhooks import (
    ValidatedWebhookIngress,
    WebhookIngressRequest,
    WebhookResult,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.webhooks import (
    RECEIVE_WEBHOOK_DELIVERY,
    ReceiveWebhookDelivery,
    WebhookDeliveryId,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookHeader,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CapabilityToken,
    CommandId,
    OccurredAt,
    PrincipalId,
)
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ConfigDict
from returns.result import Failure, Result

_DELIVERY_HEADERS = (
    "x-github-delivery",
    "x-webhook-delivery",
    "x-perdura-delivery-id",
)
_RECORDED_HEADERS = frozenset((*_DELIVERY_HEADERS, "content-type", "x-github-event"))


class WebhookRuntime(Protocol):
    @property
    def state(self) -> InstanceState: ...

    def command_time(self) -> OccurredAt: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...


class AuthorizedWebhookIngress(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    authorization: BoundaryAuthorization
    request: WebhookIngressRequest
    ingress: ValidatedWebhookIngress


class WebhookIngressAuthenticator(Protocol):
    """Transport credential verifier used before Application invocation."""

    async def authenticate_challenge(
        self,
        endpoint_id: str,
        challenge: str,
        headers: dict[str, str],
        *,
        peer: str = "",
    ) -> Result[BoundaryAuthorization, BoundaryError]: ...

    async def authenticate_delivery(
        self,
        endpoint_id: str,
        request: WebhookIngressRequest,
    ) -> Result[AuthorizedWebhookIngress, BoundaryError]: ...


class WebhookApplicationService(Protocol):
    async def ingest_authorized(
        self,
        context: BoundaryCallContext,
        runtime: WebhookRuntime,
        endpoint_id: str,
        request: WebhookIngressRequest,
        ingress: ValidatedWebhookIngress,
    ) -> Result[WebhookResult, BoundaryError]: ...


def _require_endpoint(
    runtime: WebhookRuntime,
    endpoint_id: str,
) -> WebhookEndpointConfig:
    typed_endpoint_id = WebhookEndpointId(endpoint_id)
    record = runtime.state.webhooks.endpoint(typed_endpoint_id)
    if record is None:
        detail = f"Webhook endpoint not found: endpoint_id={endpoint_id!r}"
        raise LookupError(detail)
    return record.config


def _delivery_id(headers: dict[str, str]) -> WebhookDeliveryId | None:
    normalized = {name.lower(): value for name, value in headers.items()}
    for name in _DELIVERY_HEADERS:
        value = normalized.get(name, "").strip()
        if value:
            return WebhookDeliveryId(value)
    return None


def _event_name(endpoint: WebhookEndpointConfig, headers: dict[str, str]) -> str:
    normalized = {name.lower(): value for name, value in headers.items()}
    supplied = normalized.get("x-event-name", "").strip()
    if supplied:
        return supplied
    github_event = normalized.get("x-github-event", "").strip()
    if github_event:
        return github_event
    return f"{endpoint.provider}.webhook"


def _recorded_headers(headers: dict[str, str]) -> tuple[WebhookHeader, ...]:
    normalized = {name.lower(): value for name, value in headers.items()}
    return tuple(
        WebhookHeader(name=name, value=value)
        for name, value in sorted(normalized.items())
        if name in _RECORDED_HEADERS and value != ""
    )


def _recorded_payload(payload: dict[str, object]) -> dict[str, object]:
    raw_items = payload.get("value")
    if not isinstance(raw_items, list):
        return {str(key): value for key, value in payload.items()}
    sanitized_items: list[object] = []
    for item in raw_items:
        if not isinstance(item, dict):
            sanitized_items.append(item)
            continue
        sanitized_items.append(
            {
                str(key): value
                for key, value in item.items()
                if str(key) != "clientState"
            }
        )
    return {
        str(key): sanitized_items if key == "value" else value
        for key, value in payload.items()
    }


def _command_id(
    endpoint_id: WebhookEndpointId,
    delivery_id: WebhookDeliveryId | None,
    request: WebhookIngressRequest,
    occurred_at: OccurredAt,
    *,
    event_name: str,
    payload: WebhookPayload,
    headers: WebhookHeaders,
    im_source: WebhookIMSource | None = None,
) -> CommandId:
    if delivery_id is not None:
        if im_source is not None:
            return CommandId(
                "webhook-delivery:"
                + derive_intent_digest(
                    "webhook-im-delivery",
                    str(endpoint_id),
                    im_source.account.model_dump_json(),
                    str(delivery_id),
                )
            )
        digest = derive_intent_digest(
            "webhook-delivery",
            str(endpoint_id),
            str(delivery_id),
        )
        return CommandId(f"webhook-delivery:{digest}")
    body_digest = sha256(request.body).hexdigest()
    fingerprint_input = ReceiveWebhookDelivery(
        endpoint_id=endpoint_id,
        delivery_id=delivery_id,
        event_name=event_name,
        payload=payload,
        headers=headers,
        im_source=im_source,
        # The append envelope is excluded by the same model-field names used
        # by the command's default fingerprint projector.
        message_id=derive_message_id(
            CommandId("webhook-delivery-fingerprint-input"), 0
        ),
        occurred_at=occurred_at,
    ).model_dump(mode="json", exclude={"message_id", "occurred_at"})
    fingerprint_json = canonical_json(fingerprint_input)
    digest = derive_intent_digest(
        "webhook-delivery-unkeyed",
        str(endpoint_id),
        body_digest,
        str(occurred_at),
        fingerprint_json,
    )
    return CommandId(f"webhook-delivery:{digest}")


class WebhookUseCases:
    async def ingest_authorized(
        self,
        context: BoundaryCallContext,
        runtime: WebhookRuntime,
        endpoint_id: str,
        request: WebhookIngressRequest,
        ingress: ValidatedWebhookIngress,
    ) -> Result[WebhookResult, BoundaryError]:
        expected_principal = PrincipalId(f"webhook:{endpoint_id}")
        expected_capability = CapabilityToken(f"webhook-ingress:{endpoint_id}")
        if (
            context.principal_id != expected_principal
            or expected_capability not in context.capabilities
        ):
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="Webhook authorization context does not match endpoint."
                    )
                )
            )
        return await boundary_result(
            lambda: self._ingest_validated(runtime, endpoint_id, request, ingress)
        )

    async def _ingest_validated(
        self,
        runtime: WebhookRuntime,
        endpoint_id: str,
        request: WebhookIngressRequest,
        ingress: ValidatedWebhookIngress,
    ) -> WebhookResult:
        endpoint = _require_endpoint(runtime, endpoint_id)
        delivery_id = _delivery_id(ingress.headers)
        if delivery_id is not None and runtime.state.webhooks.has_delivery(
            endpoint.endpoint_id, delivery_id, ingress.im_source
        ):
            return WebhookResult(status="ok", duplicate_delivery=True)

        occurred_at = runtime.command_time()
        event_name = _event_name(endpoint, ingress.headers)
        payload = _recorded_payload(ingress.payload)
        headers = _recorded_headers(ingress.headers)
        command_id = _command_id(
            endpoint.endpoint_id,
            delivery_id,
            request,
            occurred_at,
            event_name=event_name,
            payload=payload,
            headers=headers,
            im_source=ingress.im_source,
        )
        delivery_message_id = derive_message_id(command_id, 0)
        await runtime.submit_instance(
            Command(
                command_id=command_id,
                name=RECEIVE_WEBHOOK_DELIVERY,
                data=ReceiveWebhookDelivery(
                    endpoint_id=endpoint.endpoint_id,
                    delivery_id=delivery_id,
                    event_name=event_name,
                    payload=payload,
                    headers=headers,
                    im_source=ingress.im_source,
                    message_id=delivery_message_id,
                    occurred_at=occurred_at,
                ),
            )
        )
        return WebhookResult(status="ok")


__all__ = [
    "AuthorizedWebhookIngress",
    "WebhookApplicationService",
    "WebhookIngressAuthenticator",
    "WebhookRuntime",
    "WebhookUseCases",
]
