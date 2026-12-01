"""Normalized incoming content shared by live ingress and authorized replay."""

from perdura.abi.plugin.gateway import (
    GatewayProfile,
    InboundMessageAttachment,
    RefusedInboundItem,
)
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.kernel.communication.models import MessageAddressing, MessageContent
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import EndpointId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict


class NormalizedIngressEnvelope(BaseModel):
    """Provider-neutral input ready for one membership and commit path."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile: GatewayProfile
    endpoint_id: EndpointId
    source_account: MessagingAccountPermissionObject | None = None
    title: str = ""
    display_name: str = ""
    idempotency_key: IdempotencyKey
    content: MessageContent | None
    attachments: tuple[InboundMessageAttachment, ...] = ()
    refused_items: tuple[RefusedInboundItem, ...] = ()
    provider_reply_to_message_id: str | None = None
    interaction_parent: MessageId | None = None
    # A native button explicitly reviews all rules shown on its own card.
    # Exact changes are derived from that canonical request, never provider text.
    review_shown_rules: bool = False
    occurred_at: OccurredAt
    provider_addressing: MessageAddressing = MessageAddressing.DIRECTED
