"""What one visible Tool call produced, as its own boundary reports it.

A visible Tool invocation raises exactly one syscall at its boundary carrying
this report. The Host records the report as that operation's terminal fact, so
the control-plane Message the Agent reads is the operation's real outcome and
no layer substitutes another value for it.

The report crosses a process boundary, so it is a closed contract validated on
arrival rather than trusted as written.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import SyscallError, SyscallName
from perdura.abi.notice.message import ExternalProtocolData
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

TOOL_OUTCOME_SYSCALL = SyscallName("tool.result")
"""The one syscall name a visible Tool invocation raises at its own boundary."""

TOOL_OUTCOME_ARGUMENT = "outcome"
"""The single argument key that syscall carries the report under."""


@unique
class ToolOutcomeKind(StrEnum):
    """How a visible Tool invocation ended."""

    RETURNED = "returned"
    RAISED = "raised"


class ToolReturned(BaseModel):
    """A visible Tool call that produced a value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ToolOutcomeKind.RETURNED] = ToolOutcomeKind.RETURNED
    value: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="tool.outcome.value"),
    ]


class ToolRaised(BaseModel):
    """A visible Tool call whose body raised.

    ``developer`` holds the text the invocation audit records, which the
    Agent never reads; ``agent_sentence`` is what it reads. When the
    exception the Agent catches is an ``OperationFailure``, it carries the
    failing subsystem's own ``SyscallError`` on ``.error``, and
    ``operation_error`` is that same value: what the Agent reads in its mailbox
    is then exactly what it can read off the exception, typed fields included.
    An exception the tool raised itself has no such error and leaves it absent.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ToolOutcomeKind.RAISED] = ToolOutcomeKind.RAISED
    exception_type: str = Field(min_length=1)
    developer: DeveloperDiagnostic
    operation_error: SyscallError | None = None
    # What the Agent reads: the sentence an expected failure states, or the
    # one the sandbox assigned for any other exception.
    agent_sentence: str = Field(min_length=1)
    # The sandbox stated `agent_sentence` from an expected failure's typed
    # fields; the Host builds its error through the one expected constructor.
    expected: bool = False


ToolOutcomeReport = Annotated[
    ToolReturned | ToolRaised,
    Field(discriminator="kind"),
]

TOOL_OUTCOME_REPORT = TypeAdapter(ToolOutcomeReport)
"""Validate one boundary report arriving from the sandbox subprocess."""


__all__ = [
    "TOOL_OUTCOME_ARGUMENT",
    "TOOL_OUTCOME_REPORT",
    "TOOL_OUTCOME_SYSCALL",
    "ToolOutcomeKind",
    "ToolOutcomeReport",
    "ToolRaised",
    "ToolReturned",
]
