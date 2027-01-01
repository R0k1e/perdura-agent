"""What an Agent did in a CodeRun a released build recorded as a Step.

Released builds ran an Agent's code in Steps of a Run. The upgrade of a
released store turns each Step into a CodeRun record, each model call into an
Inference turn, and keeps here what has no native home: the code, what it
printed and returned, the calls it made and how it ended. It keeps the
Agent's side only: what it was given arrives as Messages, and the system
prompt and fixed prompt front a Step was shown are not kept.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.primitive.identities import MessageId
from pydantic import AliasPath, BaseModel, ConfigDict, Field, JsonValue


class ArchivedCodeRunStatus(StrEnum):
    """How an archived CodeRun ended."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # It had not ended when the Host that ran it stopped, or it ended before
    # its code began.
    INTERRUPTED = "interrupted"


class ArchivedToolCall(BaseModel):
    """One call the code made, as the Step recorded it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    parent_key: str | None = None
    name: str = Field(min_length=1)
    arguments: Annotated[
        JsonValue, ExternalProtocolData(protocol="syscall.request.arguments")
    ] = None
    result: Annotated[
        JsonValue, ExternalProtocolData(protocol="syscall.result.value")
    ] = None
    error: str | None = None
    source_line: int | None = Field(default=None, ge=1)
    duration_ms: float = Field(default=0.0, ge=0)
    committed_message_ids: tuple[MessageId, ...] = ()


class ArchivedCodeRunError(BaseModel):
    """Why an archived CodeRun failed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: str = Field(min_length=1)
    category: str | None = None
    location: str | None = None
    failure_code: str | None = None


class ArchivedContextBudget(BaseModel):
    """The context budget the prompt that answered with this CodeRun crossed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    projected_tokens: int = Field(ge=0)
    context_window: int = Field(ge=1)


class ArchivedToolCallFigures(BaseModel):
    """What a sum needs of one recorded call of a released CodeRun."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    name: str
    failed: bool = False
    duration_ms: float = 0.0


class ArchivedCodeRunFigures(BaseModel):
    """What a sum needs of each archive, kept beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    code_run_id: str
    execution_ms: float | None = None
    tool_calls: tuple[ArchivedToolCallFigures, ...] = ()


class ArchivedTurn(BaseModel):
    """The mailbox and observations the released Step added to the conversation."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    mailbox_content: str = Field(validation_alias=AliasPath("turn", "mailbox_content"))
    observations_content: str = Field(
        default="", validation_alias=AliasPath("turn", "observations_content")
    )
    visible_messages: tuple[AgentVisibleMessage, ...] = ()


class ArchivedCodeRun(BaseModel):
    """The Agent-level record of one CodeRun a released build ran as a Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: str = Field(min_length=1)
    status: ArchivedCodeRunStatus
    request_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The Host stopped before any of its code ran.
    before_code: bool = False
    code: str | None = None
    # An excerpt of what its code returned.
    value: str | None = None
    stdout: str = ""
    # Characters the Step did not keep of what its code printed.
    stdout_omitted: int = Field(default=0, ge=0)
    error: ArchivedCodeRunError | None = None
    execution_ms: float | None = Field(default=None, ge=0)
    tool_calls: tuple[ArchivedToolCall, ...] = ()
    # What the model answered with the code, its reasoning, and how its call
    # finished.
    reply: str | None = None
    reasoning: str | None = None
    finish_reason: str | None = None
    # The summary that replaced the code of this CodeRun and every earlier one
    # in the Agent's prompt.
    history_summary: str | None = None
    context_budget: ArchivedContextBudget | None = None


__all__ = [
    "ArchivedCodeRun",
    "ArchivedCodeRunError",
    "ArchivedCodeRunFigures",
    "ArchivedCodeRunStatus",
    "ArchivedContextBudget",
    "ArchivedToolCall",
    "ArchivedToolCallFigures",
    "ArchivedTurn",
]
