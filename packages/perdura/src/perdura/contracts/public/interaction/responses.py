"""Public interaction response transport contracts."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from perdura.abi.plugin.interaction_protocol import (
    ApprovalRuleChange,
    InteractionResponse,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionObject,
    PermissionRuleLifetime,
)
from perdura.primitive.identities import ChannelId, ContextId, MessageId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


class InteractionReply(BaseModel):
    """One exact reply to a canonical interaction request Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    reply_to_message_id: MessageId
    response: InteractionResponse


class PlaintextSecretAnswer(BaseModel):
    """Transient Dashboard input that is never valid Message content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_key: str = Field(min_length=1)
    value: SecretStr = Field(min_length=1)


class SecretInteractionReply(BaseModel):
    """Dashboard-only plaintext submission for one secret request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    reply_to_message_id: MessageId
    scope: Literal[OwnerScopeKind.CONTEXT] | None = None
    answers: tuple[PlaintextSecretAnswer, ...] = ()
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
    def _require_unique_field_keys(self) -> SecretInteractionReply:
        field_keys = tuple(answer.field_key for answer in self.answers)
        if len(field_keys) != len(set(field_keys)):
            raise ValueError(
                "SecretInteractionReply.answers: field_key values must be unique; "
                f"field_keys={field_keys!r}"
            )
        if self.rejected and self.answers:
            raise ValueError(
                "SecretInteractionReply.answers must be empty when rejected; "
                f"answer_count={len(self.answers)}"
            )
        if not self.rejected and not self.answers:
            raise ValueError(
                "SecretInteractionReply.answers must be non-empty when accepted"
            )
        if self.rejected and self.scope is not None:
            raise ValueError(
                "SecretInteractionReply.scope must be null when rejected; "
                f"scope={self.scope.value!r}"
            )
        if not self.rejected and self.scope is None:
            raise ValueError(
                "SecretInteractionReply.scope must be CONTEXT when accepted"
            )
        return self


class AuthorizationReviewStatus(StrEnum):
    OK = "ok"


class AuthorizationGrantChoice(BaseModel):
    """A future grant for one exact object the denied card asked for.

    It does not replace a NONE. The stopped operation stays stopped.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    object: PermissionObject
    level: PermissionLevel
    lifetime: PermissionRuleLifetime
    expected_revision: int = Field(ge=0)


class AuthorizationBlockReview(BaseModel):
    """One explicit operator review of a recorded denial.

    ``change`` edits the blocking rule the card showed. ``grant`` records a
    future grant for one exact missing object on that same card. Neither
    answers a waiting card or resumes the stopped operation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    request_message_id: MessageId
    change: ApprovalRuleChange | None = None
    grant: AuthorizationGrantChoice | None = None

    @model_validator(mode="after")
    def _one_review_action(self) -> AuthorizationBlockReview:
        if (self.change is None) == (self.grant is None):
            raise ValueError("Permission review names one block edit or one new grant")
        return self


class AuthorizationReviewReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: AuthorizationReviewStatus = AuthorizationReviewStatus.OK
    writer_context_id: ContextId
    rule_id: str
    revision: int = Field(ge=0)


class InteractionResult(BaseModel):
    """Committed interaction response identity and retained summary fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    context_id: ContextId
    message_id: MessageId
    name: str | None = None
    decision: str | None = None
    selected_value: str | None = None
    count: int | None = None


__all__ = [
    "AuthorizationBlockReview",
    "AuthorizationGrantChoice",
    "AuthorizationReviewReceipt",
    "AuthorizationReviewStatus",
    "InteractionReply",
    "InteractionResult",
    "PlaintextSecretAnswer",
    "SecretInteractionReply",
]
