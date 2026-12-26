"""Normalized incoming content shared by live ingress and authorized replay."""

from perdura.abi.plugin.gateway import (
    GatewayProfile,
    InboundEventRefused,
    InboundMessageAttachment,
    RefusedInboundItem,
)
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.kernel.communication.models import (
    MessageAddressing,
    MessageContent,
    UnreachedAuthor,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import EndpointId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict, Field


class AnswerNotTaken(InboundEventRefused):
    """The answer to a card had no effect, and the person who gave it is told."""

    def __init__(self, refusal: InboundEventRefused, *, told: str) -> None:
        super().__init__(
            refusal.kind, refusal.detail, request_reference=refusal.request_reference
        )
        self.told = told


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
    # Its author, when a reply posted in Perdura does not reach them.
    unreached_author: UnreachedAuthor | None
    attachments: tuple[InboundMessageAttachment, ...] = ()
    refused_items: tuple[RefusedInboundItem, ...] = ()
    provider_reply_to_message_id: str | None = None
    interaction_parent: MessageId | None = None
    # A native button explicitly reviews all rules shown on its own card.
    # Exact changes are derived from that canonical request, never provider text.
    review_shown_rules: bool = False
    # A native button names the option it answers by its number in the request.
    # The value is read from that canonical request.
    selected_option: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    occurred_at: OccurredAt
    provider_addressing: MessageAddressing = MessageAddressing.DIRECTED
