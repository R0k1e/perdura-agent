"""Webhook delivery contracts crossing the plugin boundary."""

from __future__ import annotations

import re
from typing import Annotated, NewType, Protocol

from perdura.abi.json import JsonObject
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.gateway import GatewayProfile, gateway_profile_id
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.security import SecretBindingMetadata
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

WebhookEndpointId = NewType("WebhookEndpointId", str)
WebhookDeliveryId = NewType("WebhookDeliveryId", str)
WebhookSecretRef = NewType("WebhookSecretRef", str)


def canonical_webhook_endpoint_id(value: str) -> WebhookEndpointId:
    """Require one unchanged ASCII ingress path segment."""
    if value in {".", ".."} or re.fullmatch(r"[A-Za-z0-9._~:-]+", value) is None:
        raise ValueError("Webhook endpoint identity must be one safe ingress segment")
    return WebhookEndpointId(value)


# One pattern for an Agent-chosen endpoint name, unique per owning Job.
WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"

WEBHOOK_DELIVERY_RECEIVED: MessageName = parse_message_name("webhook.delivery_received")

WEBHOOK_NO_PUBLIC_ADDRESS = "webhook_no_public_address"
WEBHOOK_NAME_TAKEN = "webhook_name_taken"
WEBHOOK_ENDPOINT_LIMIT = "webhook_endpoint_limit"
WEBHOOK_VERIFY_UNKNOWN = "webhook_verify_unknown"
WEBHOOK_CREDENTIAL_UNRESOLVED = "webhook_secret_unresolved"
WEBHOOK_CREDENTIAL_WEAK = "webhook_secret_weak"
WEBHOOK_ENDPOINT_NOT_FOUND = "webhook_endpoint_not_found"
WEBHOOK_ENDPOINT_IN_USE = "webhook_endpoint_in_use"

FIRST_DELIVERY_SCHEME_NAMES: tuple[str, ...] = (
    "hmac",
    "github",
    "gitlab",
    "bearer",
)


def first_delivery_scheme_names() -> tuple[str, ...]:
    """Agent-visible verify names offered on first delivery."""

    return FIRST_DELIVERY_SCHEME_NAMES


class WebhookEndpointRefusal(Exception):
    """Expected refusal of an Agent webhook-endpoint call."""

    code: str = ""

    def __init__(self, message: str, *, details: JsonObject) -> None:
        super().__init__(message)
        self.details = details

    @property
    def agent_sentence(self) -> str:
        return str(self)


class WebhookNoPublicAddress(WebhookEndpointRefusal):
    code = WEBHOOK_NO_PUBLIC_ADDRESS

    def __init__(self) -> None:
        super().__init__(
            "webhook registration requires a public address",
            details={},
        )

    @property
    def agent_sentence(self) -> str:
        return (
            "This instance has no public address, so no webhook endpoint was "
            "registered. The operator sets public_base_url."
        )


class WebhookNameTaken(WebhookEndpointRefusal):
    code = WEBHOOK_NAME_TAKEN

    def __init__(self, name: str) -> None:
        super().__init__(
            f"webhook registration name is taken; name={name!r}",
            details={"name": name},
        )
        self.name = name

    @property
    def agent_sentence(self) -> str:
        return (
            f"This Job already has a webhook endpoint named {self.name!r}, so "
            "nothing was registered. Choose another name, or remove the existing "
            "endpoint first."
        )


class WebhookEndpointLimit(WebhookEndpointRefusal):
    code = WEBHOOK_ENDPOINT_LIMIT

    def __init__(self, *, limit: int) -> None:
        super().__init__(
            f"webhook registration exceeds owner endpoint limit; limit={limit!r}",
            details={"limit": limit},
        )
        self.limit = limit

    @property
    def agent_sentence(self) -> str:
        return (
            f"This Job already has {self.limit} webhook endpoints, the configured "
            "limit, so nothing was registered. Remove one, or ask the operator to "
            "raise runtime.webhook_endpoints_per_job."
        )


class WebhookVerifyUnknown(WebhookEndpointRefusal):
    code = WEBHOOK_VERIFY_UNKNOWN

    def __init__(self, verify: str, *, schemes: tuple[str, ...]) -> None:
        super().__init__(
            f"webhook verification scheme is unknown; verify={verify!r}",
            details={"verify": verify, "schemes": list(schemes)},
        )
        self.verify = verify
        self.schemes = schemes

    @property
    def agent_sentence(self) -> str:
        names = ", ".join(self.schemes)
        return (
            f"verify={self.verify!r} is not a known webhook scheme, so nothing "
            f"was registered. Use one of: {names}."
        )


class WebhookSecretUnresolved(WebhookEndpointRefusal):
    code = WEBHOOK_CREDENTIAL_UNRESOLVED

    def __init__(self, name: str) -> None:
        super().__init__(
            f"webhook secret is unresolved; name={name!r}",
            details={"name": name},
        )
        self.name = name

    @property
    def agent_sentence(self) -> str:
        return (
            f"Secret {self.name!r} is not bound at Job or Instance scope, so "
            "nothing was registered. Store or collect it at job scope; a Task-"
            "scope secret cannot outlive the Task."
        )


class WebhookSecretWeak(WebhookEndpointRefusal):
    code = WEBHOOK_CREDENTIAL_WEAK

    def __init__(self, name: str) -> None:
        super().__init__(
            f"webhook secret is too weak; name={name!r}",
            details={"name": name},
        )
        self.name = name

    @property
    def agent_sentence(self) -> str:
        return (
            f"Secret {self.name!r} is too weak to verify deliveries, so nothing "
            "was registered. Use a longer random value."
        )


class WebhookEndpointNotFound(WebhookEndpointRefusal):
    code = WEBHOOK_ENDPOINT_NOT_FOUND

    def __init__(self, endpoint_id: str) -> None:
        super().__init__(
            f"webhook endpoint is not found; endpoint_id={endpoint_id!r}",
            details={"endpoint_id": endpoint_id},
        )
        self.endpoint_id = endpoint_id

    @property
    def agent_sentence(self) -> str:
        return (
            f"No webhook endpoint with id {self.endpoint_id!r} belongs to this "
            "Job, so nothing was removed. events.webhook.list() returns the "
            "endpoints this Job can remove."
        )


class WebhookEndpointInUse(WebhookEndpointRefusal):
    code = WEBHOOK_ENDPOINT_IN_USE

    def __init__(self, endpoint_id: str, *, subscription_ids: tuple[str, ...]) -> None:
        super().__init__(
            f"webhook endpoint is in use; endpoint_id={endpoint_id!r}",
            details={
                "endpoint_id": endpoint_id,
                "subscription_ids": list(subscription_ids),
            },
        )
        self.endpoint_id = endpoint_id
        self.subscription_ids = subscription_ids

    @property
    def agent_sentence(self) -> str:
        return (
            f"Webhook endpoint {self.endpoint_id!r} still has an active "
            "subscription, so nothing was removed. Unsubscribe first."
        )


# The one template for where an inbound call for an endpoint arrives. The
# ingress router registers this exact string, and every URL shown to a reader is
# built from it, so a route change cannot leave a published URL behind.
WEBHOOK_INGRESS_PATH = "/ingress/v1/webhooks/{endpoint_id}"


def build_webhook_ingress_url(
    public_base_url: str, endpoint_id: WebhookEndpointId
) -> str:
    """The URL an inbound call for ``endpoint_id`` is made to.

    Absolute when the instance publishes a base URL, and otherwise the path
    alone, which resolves against whichever origin the reader reached the
    instance on. Never empty: the endpoint always has somewhere calls land.
    """
    path = WEBHOOK_INGRESS_PATH.format(
        endpoint_id=canonical_webhook_endpoint_id(endpoint_id)
    )
    normalized = public_base_url.rstrip("/")
    if not normalized:
        return path
    return f"{normalized}{path}"


class WebhookEndpointPort(Protocol):
    @property
    def endpoint_id(self) -> WebhookEndpointId: ...

    @property
    def provider(self) -> str: ...


WebhookPayload = Annotated[
    JsonValue,
    ExternalProtocolData(protocol="webhook.delivery.payload"),
]


class WebhookHeader(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    value: str


WebhookHeaders = tuple[WebhookHeader, ...]


class WebhookIMSource(BaseModel):
    """Receive-time IM identity proven by the endpoint and its live transport."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile: GatewayProfile
    account: MessagingAccountPermissionObject
    credential_binding: SecretBindingMetadata

    @model_validator(mode="after")
    def _require_one_account(self) -> WebhookIMSource:
        if (
            self.profile.retired
            or self.profile.owner != self.account.owner
            or self.profile.platform != self.account.platform
            or self.profile.connection_name != self.account.profile_name
            or self.profile.profile_id
            != gateway_profile_id(
                self.account.owner, self.account.platform, self.account.profile_name
            )
            or self.credential_binding.owner != self.account.owner
        ):
            raise ValueError(
                "Webhook IM source requires one exact authenticated account namespace"
            )
        return self


class WebhookDeliveryReceived(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    delivery_id: WebhookDeliveryId | None
    event_name: str
    payload: Annotated[
        JsonValue | None,
        ExternalProtocolData(protocol="webhook.delivery.payload"),
    ] = None
    headers: WebhookHeaders
    im_source: WebhookIMSource | None = None

    @field_validator("payload")
    @classmethod
    def _payload_object(cls, value: JsonValue | None) -> JsonValue | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("WebhookDeliveryReceived.payload must be a JSON object")
        return value

    @field_validator("headers")
    @classmethod
    def _unique_headers(cls, value: WebhookHeaders) -> WebhookHeaders:
        names = tuple(header.name for header in value)
        if len(names) != len(frozenset(names)):
            raise ValueError("WebhookDeliveryReceived.headers must be unique")
        return tuple(sorted(value, key=lambda header: header.name))


__all__ = [
    "FIRST_DELIVERY_SCHEME_NAMES",
    "WEBHOOK_CREDENTIAL_UNRESOLVED",
    "WEBHOOK_CREDENTIAL_WEAK",
    "WEBHOOK_DELIVERY_RECEIVED",
    "WEBHOOK_ENDPOINT_IN_USE",
    "WEBHOOK_ENDPOINT_LIMIT",
    "WEBHOOK_ENDPOINT_NOT_FOUND",
    "WEBHOOK_INGRESS_PATH",
    "WEBHOOK_NAME_TAKEN",
    "WEBHOOK_NO_PUBLIC_ADDRESS",
    "WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN",
    "WEBHOOK_VERIFY_UNKNOWN",
    "WebhookDeliveryId",
    "WebhookDeliveryReceived",
    "WebhookEndpointId",
    "WebhookEndpointInUse",
    "WebhookEndpointLimit",
    "WebhookEndpointNotFound",
    "WebhookEndpointPort",
    "WebhookEndpointRefusal",
    "WebhookHeader",
    "WebhookHeaders",
    "WebhookIMSource",
    "WebhookNameTaken",
    "WebhookNoPublicAddress",
    "WebhookPayload",
    "WebhookSecretRef",
    "WebhookSecretUnresolved",
    "WebhookSecretWeak",
    "WebhookVerifyUnknown",
    "build_webhook_ingress_url",
    "canonical_webhook_endpoint_id",
    "first_delivery_scheme_names",
]
