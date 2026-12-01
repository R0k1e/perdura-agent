from __future__ import annotations

import types
from dataclasses import dataclass
from enum import StrEnum, unique
from typing import Annotated

from perdura.abi.notice.message import ExternalProtocolData
from perdura.primitive.identities import OccurredAt
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator


class KernelError(Exception):
    """Normalized agent-facing tool failure exposed by the execution ABI."""


def strip_implementation_traceback(exc: BaseException) -> None:
    """Drop `/perdura/` frames so Agent-visible traceback is Agent code only."""

    kept: list[types.TracebackType] = []
    current = exc.__traceback__
    while current is not None:
        filename = current.tb_frame.f_code.co_filename.replace("\\", "/")
        if not _is_implementation_path(filename):
            kept.append(current)
        current = current.tb_next
    rebuilt: types.TracebackType | None = None
    for frame_tb in reversed(kept):
        rebuilt = types.TracebackType(
            rebuilt, frame_tb.tb_frame, frame_tb.tb_lasti, frame_tb.tb_lineno
        )
    exc.__traceback__ = rebuilt


_REPORTED_ATTRIBUTE = "__perdura_failure_reported__"


def mark_failure_reported(error: BaseException) -> None:
    """Record on this exact exception object that a tool result row stated it.

    Set by the visible-tool invocation after it has reported the outcome, so the
    Step's report can leave the failure to that row. The mark lives on the
    object, so identity is the proof: an exception the Agent's code wraps with
    `raise ... from` is a different object and is not marked.
    """

    try:
        setattr(error, _REPORTED_ATTRIBUTE, True)
    except AttributeError:
        return


def failure_was_reported(error: BaseException) -> bool:
    """Whether a reported tool result row already stated this exact exception."""

    return getattr(error, _REPORTED_ATTRIBUTE, False) is True


def _is_implementation_path(filename: str) -> bool:
    if filename in {"<agent>", "<string>"} or filename.endswith("/<agent>"):
        return False
    parts = filename.replace("\\", "/").split("/")
    if "site-packages" in parts:
        index = parts.index("site-packages")
        return index + 1 < len(parts) and parts[index + 1].startswith("perdura")
    if "src" in parts:
        index = parts.index("src")
        return index + 1 < len(parts) and parts[index + 1] == "perdura"
    return False


class ToolCallRecord(BaseModel):
    """Structured record of a single tool invocation within one exec step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str = Field(min_length=1)
    invocation_key: str = Field(min_length=1)
    parent_invocation_key: str | None = None
    args: Annotated[JsonValue, ExternalProtocolData(protocol="tool.call.args")]
    result: Annotated[JsonValue, ExternalProtocolData(protocol="tool.call.result")]
    duration_ms: float = Field(ge=0)
    error: str | None = None
    # The Agent statement that issued this call. Absent for a Step with no
    # tracked code; never zero, because line numbering starts at one.
    source_line: Annotated[int, Field(gt=0)] | None = None

    @field_validator("parent_invocation_key")
    @classmethod
    def _validate_optional_identity(cls, value: str | None) -> str | None:
        if value is not None and value.strip() == "":
            raise ValueError("ToolCallRecord optional identity must be non-empty")
        return value


@unique
class ShellStream(StrEnum):
    """Which of a command's two output streams a line was written to."""

    STDOUT = "stdout"
    STDERR = "stderr"


@dataclass(frozen=True)
class ShellOutputRun:
    """Consecutive lines of one stream that reached the Host together.

    ``at`` is the Host's clock when it read them, in seconds since the epoch.
    The two streams are two pipes, so writes to different streams that the
    Host reads in one pass are ordered by that read, not by the writes.
    """

    stream: ShellStream
    lines: int
    at: float


@dataclass(frozen=True)
class ShellOutput:
    """What one command has written, per stream and in the order it arrived.

    ``order`` covers every line of ``stdout`` and ``stderr``, a line being the
    text up to a newline and an unterminated last line counting as one.
    """

    stdout: str
    stderr: str
    order: tuple[ShellOutputRun, ...] = ()


class ShellExecutionInterval(BaseModel):
    """A wall start paired with elapsed time from the monotonic clock."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    started_at: OccurredAt
    seconds: float = Field(ge=0, allow_inf_nan=False)


class ShellCommandResult(BaseModel):
    """Terminal result of one shell invocation, as returned by ``get()``.

    The process outcome. Whether that result has arrived is the invocation
    Handle's own result capability. The exit status decides the outcome: a
    command that exited 0 has this result, and ``refusals`` states what the
    sandbox refused it along the way, one sentence each. A command that met a
    refusal and exited otherwise has no result: it is a failure, and ``get()``
    raises ``ShellBoundaryDenied``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    exit_code: int | None
    stdout: str
    stderr: str
    refusals: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class ShellResult:
    """Terminal outcome of one command run through ``ctx.shell_runtime``.

    Streams carry the command output retained by its capture policy.
    """

    stdout: str
    stderr: str
    exit_code: int
    order: tuple[ShellOutputRun, ...] = ()
    stdout_overflowed: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @property
    def output(self) -> ShellOutput:
        return ShellOutput(stdout=self.stdout, stderr=self.stderr, order=self.order)


@dataclass(frozen=True)
class CheckResult:
    """Static analysis results from checking code in the sandbox namespace."""

    errors: tuple[str, ...]
    warnings: tuple[str, ...]


__all__ = [
    "CheckResult",
    "KernelError",
    "ShellOutput",
    "ShellOutputRun",
    "ShellResult",
    "ShellStream",
    "ToolCallRecord",
    "failure_was_reported",
    "mark_failure_reported",
    "strip_implementation_traceback",
]
