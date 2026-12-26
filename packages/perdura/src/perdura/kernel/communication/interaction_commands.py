"""Atomic native permission admission, interaction answers and Context rules."""

from __future__ import annotations

from perdura.abi.plugin.interaction_protocol import (
    InteractionResponse,
)
from perdura.kernel.communication.message_commands import (
    PostCommunicationMessage,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SecretBindingId,
    SecretName,
    SecretRevision,
)
from pydantic import BaseModel, ConfigDict, Field

ADMIT_PERMISSION_APPROVAL = CommandName("communication.admit_permission_approval")
RESOLVE_INTERACTION = CommandName("communication.resolve_interaction")


class InteractionSecretBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: SecretName
    revision: SecretRevision
    binding_identity: SecretBindingId


class ResolveInteraction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    # None for a card a subscription raised.
    run_id: RunId | None
    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    request_message_id: MessageId
    response_message_id: MessageId
    response: InteractionResponse
    policy_message_ids: tuple[MessageId, ...]
    secret_bindings: tuple[InteractionSecretBinding, ...]
    occurred_at: OccurredAt
    # The Host answered from the person's rules or access level; nobody did.
    answered_by_policy: bool = False


class AdmitPermissionApproval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    post: PostCommunicationMessage
    # Present only for a waiting card tied to one pre-effect operation.
    # The note commits in this same command, so a crash cannot keep the card
    # without the operation, or the operation without the card.
    operation_id: OperationId | None = None
    authorization_message_id: MessageId | None = None
    # Whether the call ends with its code: ``OperationAuthorization``.
    needs_its_code: bool = False
    # What other Channels are told of the card. They commit with a new card and
    # not at all when a pending one is kept, so each is told once.
    notices: tuple[PostCommunicationMessage, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
