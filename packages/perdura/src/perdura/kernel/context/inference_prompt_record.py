"""The raw record of one request to a model, as that model received it.

A request is recorded just before it is sent, so a refused, interrupted or
unanswered request has a record too. Modern requests already have an immutable
admission. A retained request that predates this admission can establish its
historical authority when the original Run facts prove it. The runtime reads
the resulting admission; the Dashboard, trajectory export and raw history
read the request on demand. The message log keeps long texts once by content.
"""

from __future__ import annotations

from enum import StrEnum
from hashlib import sha256
from typing import Annotated

from perdura.abi.notice.message import (
    ExternalProtocolData,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.context_sections import (
    PromptChange,
    PromptRoom,
    PromptSending,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

RECORD_INFERENCE_PROMPT = CommandName("inference.record_prompt")
INFERENCE_PROMPT_RECORDED = parse_message_name("inference.prompt_recorded")


class InferencePromptPurpose(StrEnum):
    REPLY = "reply"
    MAINTENANCE = "maintenance"
    NAMING = "naming"


class PromptParts(BaseModel):
    """The cuts in a recorded request, in characters of the masked text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sections: tuple[tuple[str, int], ...]
    input_ids: tuple[MessageId, ...]
    # Message number and bounds in the masked text, in input order.
    input_spans: tuple[tuple[int, int, int], ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    current_message: int
    guides: tuple[tuple[int, int], ...]
    memory_hits: tuple[tuple[int, int], ...]
    kept_steps: tuple[int, ...]
    leaving: tuple[str, ...]
    unshown: tuple[str, ...]
    prefix: str | None


class InferencePromptRecorded(BaseModel):
    """One request: its messages and tools in the shape every Provider adapter reads.

    Media stands as its path and digest, and a configured secret as its
    placeholder.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    purpose: InferencePromptPurpose
    # The inference whose turn sent it; a naming request belongs to none.
    inference_id: OperationId | None = None
    turn: int = Field(default=0, ge=0)
    model_id: str
    requested_at: OccurredAt
    # Names the exact content: two requests with one revision are the same.
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    messages: Annotated[JsonValue, ExternalProtocolData(protocol="provider.messages")]
    tools: Annotated[JsonValue, ExternalProtocolData(protocol="provider.tools")]
    parts: PromptParts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _request_identity(self) -> InferencePromptRecorded:
        if self.run_id is None and self.inference_id is None:
            raise ValueError(
                "A recorded provider request requires its execution identity"
            )
        return self


class RecordInferencePrompt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource
    request: InferencePromptRecorded
    sent_chars: int = Field(default=0, ge=0)
    room: PromptRoom | None = None
    sending: PromptSending | None = None
    inline: tuple[PromptChange, ...] = ()
    full: bool = False


def prompt_revision(messages: JsonValue, tools: JsonValue) -> str:
    return sha256(
        canonical_json({"messages": messages, "tools": tools}).encode()
    ).hexdigest()
