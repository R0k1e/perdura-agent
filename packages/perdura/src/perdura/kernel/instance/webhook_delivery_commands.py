"""Immutable command and message payloads for instance webhook deliveries."""

from __future__ import annotations

import re
from enum import StrEnum, unique

from perdura.abi.plugin.gateway import (
    GatewayProfileId,
    IMIngressMechanism,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import (
    WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN,
    WebhookDeliveryId,
    WebhookEndpointId,
    WebhookHeaders,
    WebhookIMSource,
    WebhookPayload,
    WebhookSecretRef,
    canonical_webhook_endpoint_id,
)
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.instance.webhook_delivery_state import WebhookTargetOutcome
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

_OWNED_ENDPOINT_NAME = re.compile(WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN)


@unique
class WebhookAuthKind(StrEnum):
    NONE = "none"
    GITHUB_SIGNATURE = "github_signature"
    HMAC_SHA256 = "hmac_sha256"
    LINE_SIGNATURE = "line_signature"
    BEARER_CREDENTIAL = "bearer_token"
    GITLAB_CREDENTIAL = "gitlab_token"
    TELEGRAM_CREDENTIAL = "telegram_secret_token"
    MSGRAPH_CLIENT_STATE = "msgraph_client_state"


class WebhookEventTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    subscription_id: SubscriptionId


class WebhookEndpointConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    provider: str = Field(min_length=1)
    public_base_url: str = ""
    enabled_mechanisms: tuple[IMIngressMechanism, ...] = ()
    auth_kind: WebhookAuthKind = WebhookAuthKind.NONE
    credential_ref: WebhookSecretRef | None = None
    credential_binding: SecretBindingMetadata | None = None
    max_body_bytes: int = Field(default=1_048_576, gt=0)
    rate_limit: int = Field(default=0, ge=0)
    deliver_only: bool = False
    targets: tuple[WebhookEventTarget, ...] = ()
    owner_context_id: ContextId | None = None
    profile_id: GatewayProfileId | None = None
    im_account: MessagingAccountPermissionObject | None = None
    name: str = ""
    registered_at: OccurredAt | None = None
    secret_generated: bool = False

    @field_validator("endpoint_id")
    @classmethod
    def _endpoint_id_nonempty(cls, value: WebhookEndpointId) -> WebhookEndpointId:
        return canonical_webhook_endpoint_id(value)

    @field_validator("enabled_mechanisms")
    @classmethod
    def _sorted_mechanisms(
        cls, value: tuple[IMIngressMechanism, ...]
    ) -> tuple[IMIngressMechanism, ...]:
        # Sorted, not a frozenset: registering an endpoint is fingerprinted
        # from its JSON dump, and a set dumps in hash-seed-dependent order.
        return tuple(sorted(set(value)))

    @field_validator("targets")
    @classmethod
    def _unique_targets(
        cls, value: tuple[WebhookEventTarget, ...]
    ) -> tuple[WebhookEventTarget, ...]:
        keys = tuple((target.context_id, target.subscription_id) for target in value)
        if len(keys) != len(frozenset(keys)):
            raise ValueError("WebhookEndpointConfig.targets must be unique")
        return tuple(
            sorted(
                value,
                key=lambda target: (
                    str(target.context_id),
                    str(target.subscription_id),
                ),
            )
        )

    @model_validator(mode="after")
    def _auth_requires_ref(self) -> WebhookEndpointConfig:
        if self.im_account is not None and (
            self.profile_id
            != gateway_profile_id(
                self.im_account.owner,
                self.im_account.platform,
                self.im_account.profile_name,
            )
            or self.provider != self.im_account.platform
            or self.auth_kind is WebhookAuthKind.NONE
            or self.credential_binding is None
            or self.credential_binding.owner != self.im_account.owner
        ):
            raise ValueError(
                "IM webhook endpoint requires its exact account and credential owner"
            )
        if (
            self.auth_kind is WebhookAuthKind.NONE
            and self.credential_binding is not None
        ):
            raise ValueError(
                "Unauthenticated webhook cannot carry a credential binding"
            )
        if self.auth_kind is not WebhookAuthKind.NONE:
            if (
                self.credential_binding is None
                or self.credential_binding.name != self.credential_ref
            ):
                raise ValueError(
                    "Authenticated webhook requires its exact credential binding"
                )
            if (
                self.owner_context_id is None
                and self.credential_binding.owner.scope is not OwnerScopeKind.INSTANCE
            ):
                raise ValueError(
                    "Instance webhook credential requires its actual Instance owner"
                )
        if self.auth_kind is WebhookAuthKind.NONE and self.credential_ref is not None:
            raise ValueError("WebhookAuthKind.NONE cannot carry credential_ref")
        if self.auth_kind is not WebhookAuthKind.NONE and self.credential_ref is None:
            raise ValueError(f"{self.auth_kind!s} requires credential_ref")
        if self.credential_ref is not None and not str(self.credential_ref).strip():
            raise ValueError("credential_ref must be non-empty")
        owned = self.owner_context_id is not None
        if owned != bool(self.name):
            raise ValueError(
                "WebhookEndpointConfig owner fields must be job, task and name together"
            )
        if owned:
            if _OWNED_ENDPOINT_NAME.fullmatch(self.name) is None:
                raise ValueError(
                    "WebhookEndpointConfig.name must match [a-z0-9][a-z0-9-]{0,39}"
                )
            if not self.deliver_only:
                raise ValueError("an owned webhook endpoint must be deliver_only")
            if self.auth_kind is WebhookAuthKind.NONE:
                raise ValueError(
                    "an owned webhook endpoint cannot use WebhookAuthKind.NONE"
                )
        return self


class ReceiveWebhookDelivery(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId
    delivery_id: WebhookDeliveryId | None
    event_name: str = Field(min_length=1)
    payload: WebhookPayload
    headers: WebhookHeaders
    im_source: WebhookIMSource | None = None
    message_id: MessageId
    occurred_at: OccurredAt

    @field_validator("payload")
    @classmethod
    def _payload_object(cls, value: JsonValue) -> JsonValue:
        if not isinstance(value, dict):
            raise ValueError("ReceiveWebhookDelivery.payload must be a JSON object")
        return value

    @field_validator("headers")
    @classmethod
    def _unique_headers(cls, value: WebhookHeaders) -> WebhookHeaders:
        names = tuple(header.name for header in value)
        if len(names) != len(frozenset(names)):
            raise ValueError("ReceiveWebhookDelivery.headers must be unique")
        return tuple(sorted(value, key=lambda header: header.name))


class MarkWebhookDeliveryRouted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    received_message_id: MessageId
    effect_count: int = Field(ge=0)
    message_id: MessageId
    occurred_at: OccurredAt
    delivery_record_limit: int = Field(default=256, ge=1)


class RecordWebhookTargetOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    received_message_id: MessageId
    outcome: WebhookTargetOutcome
    message_id: MessageId
    occurred_at: OccurredAt


class WebhookEndpointRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    config: WebhookEndpointConfig


class WebhookEndpointRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: WebhookEndpointId


class WebhookDeliveryRouted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    received_message_id: MessageId
    effect_count: int = Field(ge=0)
    delivery_record_limit: int = Field(default=256, ge=1)


def refuse_register_webhook_endpoint(
    config: WebhookEndpointConfig,
    *,
    taken_endpoint_ids: frozenset[WebhookEndpointId],
    owned: tuple[WebhookEndpointConfig, ...],
    owner_endpoint_limit: int,
) -> None:
    """Refuse a register that the Instance state already contradicts."""

    if config.endpoint_id in taken_endpoint_ids:
        raise ValueError(
            "webhook registration requires a unique endpoint; "
            f"endpoint_id={config.endpoint_id!r}"
        )
    if not config.deliver_only:
        if not config.public_base_url.strip():
            raise ValueError(
                "webhook registration requires a public base url; "
                f"endpoint_id={config.endpoint_id!r}"
            )
        if IMIngressMechanism.WEBHOOK not in config.enabled_mechanisms:
            raise ValueError(
                "webhook registration requires the webhook ingress mechanism "
                f"enabled; endpoint_id={config.endpoint_id!r} "
                f"enabled_mechanisms={sorted(m.value for m in config.enabled_mechanisms)!r}"
            )
    owner_context_id = config.owner_context_id
    if owner_context_id is None:
        return
    taken = next((item for item in owned if item.name == config.name), None)
    if taken is not None:
        raise ValueError(
            "webhook registration name is taken; "
            f"name={config.name!r} "
            f"endpoint_id={taken.endpoint_id!r}"
        )
    if len(owned) >= owner_endpoint_limit:
        raise ValueError(
            "webhook registration exceeds owner endpoint limit; "
            f"owner_job_id={owner_context_id!r} "
            f"limit={owner_endpoint_limit!r}"
        )


class WebhookTargetOutcomeRecorded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    received_message_id: MessageId
    outcome: WebhookTargetOutcome


__all__ = [
    "MarkWebhookDeliveryRouted",
    "ReceiveWebhookDelivery",
    "RecordWebhookTargetOutcome",
    "WebhookAuthKind",
    "WebhookDeliveryRouted",
    "WebhookEndpointConfig",
    "WebhookEndpointRegistered",
    "WebhookEndpointRemoved",
    "WebhookEventTarget",
    "WebhookTargetOutcomeRecorded",
    "refuse_register_webhook_endpoint",
]
