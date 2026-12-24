"""Public interaction response transport contracts."""

from __future__ import annotations

from typing import Literal

from perdura.abi.plugin.interaction_protocol import (
    InteractionResponse,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InferenceAddress,
    MessageId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


class DashboardInteractionReply(BaseModel):
    """One exact reply to a canonical interaction request Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    reply_to_message_id: MessageId
    response: InteractionResponse


class DashboardPlaintextSecretAnswer(BaseModel):
    """Transient Dashboard input that is never valid Message content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_key: str = Field(min_length=1)
    value: SecretStr = Field(min_length=1)


class DashboardSecretInteractionReply(BaseModel):
    """Dashboard-only plaintext submission for one secret request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    reply_to_message_id: MessageId
    scope: Literal[OwnerScopeKind.CONTEXT] | None = None
    answers: tuple[DashboardPlaintextSecretAnswer, ...] = ()
    rejected: bool = False
    comment: str = ""

    @field_validator("scope")
    @classmethod
    def _validate_scope(cls, value: OwnerScopeKind | None) -> OwnerScopeKind | None:
        if value is None:
            return None
        if value is not OwnerScopeKind.CONTEXT:
            raise ValueError("Interaction declarations belong to the owning Context")
        return value

    @model_validator(mode="after")
    def _require_unique_field_keys(self) -> DashboardSecretInteractionReply:
        field_keys = tuple(answer.field_key for answer in self.answers)
        if len(field_keys) != len(set(field_keys)):
            raise ValueError(
                "DashboardSecretInteractionReply.answers: field_key values must be unique; "
                f"field_keys={field_keys!r}"
            )
        if self.rejected and self.answers:
            raise ValueError(
                "DashboardSecretInteractionReply.answers must be empty when rejected; "
                f"answer_count={len(self.answers)}"
            )
        if not self.rejected and not self.answers:
            raise ValueError(
                "DashboardSecretInteractionReply.answers must be non-empty when accepted"
            )
        if self.rejected and self.scope is not None:
            raise ValueError(
                "DashboardSecretInteractionReply.scope must be null when rejected; "
                f"scope={self.scope.value!r}"
            )
        if not self.rejected and self.scope is None:
            raise ValueError(
                "DashboardSecretInteractionReply.scope must be CONTEXT when accepted"
            )
        return self


class DashboardInteractionResult(BaseModel):
    """Committed interaction response identity and retained summary fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    context_id: ContextId
    # None for a card a CodeRun or a subscription raised, which no Inference owns.
    inference_id: InferenceAddress | None
    message_id: MessageId
    name: str | None = None
    decision: str | None = None
    selected_value: str | None = None
    count: int | None = None


__all__ = [
    "DashboardInteractionReply",
    "DashboardInteractionResult",
    "DashboardPlaintextSecretAnswer",
    "DashboardSecretInteractionReply",
]
