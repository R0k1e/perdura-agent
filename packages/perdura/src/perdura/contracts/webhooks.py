from __future__ import annotations

from perdura.abi.plugin.webhook import WebhookIMSource
from pydantic import BaseModel, ConfigDict


class WebhookIngressRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    body: bytes
    headers: dict[str, str]
    peer: str = ""


class WebhookResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    duplicate_delivery: bool = False


class ValidatedWebhookIngress(BaseModel):
    """Type-boundary rationale: provider payload stays opaque after Infra validates the protocol body."""

    model_config = ConfigDict(frozen=True)

    payload: dict[str, object]
    headers: dict[str, str]
    im_source: WebhookIMSource | None = None


__all__ = (
    "ValidatedWebhookIngress",
    "WebhookIngressRequest",
    "WebhookResult",
)
