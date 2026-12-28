"""The wire protocol between the Host and the sandbox for concurrent CodeRuns.

The Host starts a CodeRun with ``code_run_start`` and may cancel it with
``code_run_cancel``; the sandbox answers each start with exactly one
``code_run_result``. When only calls the code submitted still run, it says so
first with ``code_run_own_end``. Several CodeRuns run at once, so each message names its
CodeRun by its submission token.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from perdura.abi.execution.file_read_capture import (
    CapturedFileRead,
    CapturedSourceReads,
)
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.python_value import HandleResultRef
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.json import JsonObject
from perdura.kernel.context.code_run_primitives import (
    TRACEBACK_CHARS,
    CodeDecisionRequest,
    CodeRunStopPoint,
)
from perdura.kernel.execution.public_value_projection import (
    PythonValuePublicProjection,
)
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.execution.workspace_changes import WorkspaceChanges
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field

CODE_RUN_START = "code_run_start"
# A CodeRun's code compiles under this prefix and its own token.
CODE_RUN_FILENAME_PREFIX = "<coderun:"
CODE_RUN_CANCEL = "code_run_cancel"
CODE_RUN_RESULT = "code_run_result"
CODE_RUN_TASK_FAILURE = "code_run_task_failure"
# The code's own lines and tasks have ended; calls it submitted still run.
CODE_RUN_OWN_END = "code_run_own_end"
# Where the sandbox's monitor thread records each running CodeRun's position,
# relative to the runtime-artifact root, so a Host that kills the process can
# still say where each CodeRun stopped.
CODE_RUN_POSITIONS_FILE = "code-run-positions.json"
CODE_RUN_STACKS_FILE = "code-run-stacks.txt"
# Where the monitor thread records the CodeRun whose synchronous code holds the
# event loop past the threshold; an empty object while the loop turns.
CODE_RUN_LOOP_FILE = "code-run-loop.json"


class CodeRunTaskFailure(BaseModel):
    """The first failure and the other sites in one batch of broken tasks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stopped_at: CodeRunStopPoint
    detail: str
    count: int = Field(ge=1)
    other_lines: tuple[int, ...]

    def followed_by(self, later: CodeRunTaskFailure) -> CodeRunTaskFailure:
        lines = set(self.other_lines).union(later.other_lines)
        if later.stopped_at.line is not None:
            lines.add(later.stopped_at.line)
        lines.discard(self.stopped_at.line)
        return self.model_copy(
            update={
                "count": self.count + later.count,
                "other_lines": tuple(sorted(lines)),
            }
        )


class CodeRunFileLimit(BaseModel):
    """A narrower file boundary than the process's own, for one CodeRun."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile: SandboxProfile
    reason: str


class CodeRunExit(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_DECISION = "needs_decision"


@dataclass(frozen=True)
class SandboxCodeRunResult:
    """What the sandbox reports when one CodeRun ends."""

    exit: CodeRunExit
    detail: str
    value: PythonValueGraph | HandleResultRef | None
    value_excerpt: str | None
    value_projection: PythonValuePublicProjection | None
    traceback: str | None
    exception_type: str | None
    failed_line: int | None
    decision: CodeDecisionRequest | None
    stdout_tail: str
    stderr_tail: str
    printed_sha256: str
    file_writes: tuple[CapturedFileWrite, ...]
    failed_operation_id: OperationId | None = None
    file_reads: tuple[CapturedFileRead, ...] = ()
    # The versions of the files this code read and has not reported yet.
    source_reads: CapturedSourceReads | None = None
    # What the code left in me.context against what it read; None when it
    # did not read me.context or changed nothing.
    context_edit: JsonObject | None = None
    namespace_reads: tuple[str, ...] = ()
    # Bounded summary of workspace paths that changed while this CodeRun ran.
    workspace_changes: WorkspaceChanges | None = None


def parse_code_run_result(
    msg: dict[str, Any],
    *,
    value: PythonValueGraph | HandleResultRef | None,
) -> SandboxCodeRunResult:
    """Validate one ``code_run_result`` message whose value was already read."""

    raw_projection = msg.get("value_projection")
    raw_decision = msg.get("decision")
    raw_writes = msg.get("file_writes") or []
    raw_namespace_reads = msg.get("namespace_reads", [])
    if not isinstance(raw_namespace_reads, list) or not all(
        isinstance(item, str) for item in raw_namespace_reads
    ):
        raise ValueError("code_run_result.namespace_reads must be a list of strings")
    if not isinstance(raw_writes, list):
        raise ValueError("code_run_result.file_writes must be a list")
    raw_reads = msg.get("file_reads") or []
    if not isinstance(raw_reads, list):
        raise ValueError("code_run_result.file_reads must be a list")
    failed_line = msg.get("failed_line")
    traceback_text = msg.get("traceback")
    return SandboxCodeRunResult(
        exit=CodeRunExit(str(msg.get("exit"))),
        detail=str(msg.get("detail") or ""),
        value=value,
        value_excerpt=(
            msg["value_excerpt"] if isinstance(msg.get("value_excerpt"), str) else None
        ),
        value_projection=(
            None
            if raw_projection is None
            else PythonValuePublicProjection.model_validate(raw_projection)
        ),
        traceback=(
            traceback_text[-TRACEBACK_CHARS:]
            if isinstance(traceback_text, str)
            else None
        ),
        exception_type=(
            msg["exception_type"]
            if isinstance(msg.get("exception_type"), str)
            else None
        ),
        failed_line=(
            failed_line if type(failed_line) is int and failed_line > 0 else None
        ),
        failed_operation_id=OperationId(msg["failed_operation_id"])
        if isinstance(msg.get("failed_operation_id"), str)
        else None,
        decision=(
            None
            if raw_decision is None
            else CodeDecisionRequest.model_validate(raw_decision)
        ),
        stdout_tail=str(msg.get("stdout_tail") or ""),
        stderr_tail=str(msg.get("stderr_tail") or ""),
        printed_sha256=str(msg["printed_sha256"]),
        file_writes=tuple(
            CapturedFileWrite.model_validate(item) for item in raw_writes
        ),
        file_reads=tuple(CapturedFileRead.model_validate(item) for item in raw_reads),
        source_reads=(
            None
            if msg.get("source_reads") is None
            else CapturedSourceReads.model_validate(msg["source_reads"])
        ),
        context_edit=(
            msg["context_edit"] if isinstance(msg.get("context_edit"), dict) else None
        ),
        namespace_reads=tuple(raw_namespace_reads),
        workspace_changes=(
            None
            if msg.get("workspace_changes") is None
            else WorkspaceChanges.model_validate(msg["workspace_changes"])
        ),
    )


@dataclass(frozen=True)
class CodeRunLoopBlock:
    """The CodeRun holding its process's event loop, and for how long."""

    token: str
    blocked_seconds: float
    stopped_at: CodeRunStopPoint


def read_code_run_loop_block(artifacts_root: Path) -> CodeRunLoopBlock | None:
    """The CodeRun the monitor thread last saw holding the event loop, if any."""

    try:
        raw = json.loads((artifacts_root / CODE_RUN_LOOP_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not raw:
        return None
    token = raw.get("token")
    seconds = raw.get("blocked_seconds")
    if not isinstance(token, str) or not isinstance(seconds, int | float):
        return None
    try:
        stopped_at = CodeRunStopPoint.model_validate(
            {"line": raw.get("line"), "text": raw.get("text")}
        )
    except ValueError:
        return None
    return CodeRunLoopBlock(
        token=token, blocked_seconds=float(seconds), stopped_at=stopped_at
    )


def read_code_run_positions(artifacts_root: Path) -> dict[str, CodeRunStopPoint]:
    """The last position the monitor thread recorded for each running CodeRun."""

    path = artifacts_root / CODE_RUN_POSITIONS_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    positions: dict[str, CodeRunStopPoint] = {}
    for token, item in raw.items():
        if not isinstance(item, dict):
            continue
        try:
            positions[str(token)] = CodeRunStopPoint.model_validate(item)
        except ValueError:
            continue
    return positions


__all__ = [
    "CODE_RUN_CANCEL",
    "CODE_RUN_FILENAME_PREFIX",
    "CODE_RUN_LOOP_FILE",
    "CODE_RUN_OWN_END",
    "CODE_RUN_POSITIONS_FILE",
    "CODE_RUN_RESULT",
    "CODE_RUN_STACKS_FILE",
    "CODE_RUN_START",
    "CODE_RUN_TASK_FAILURE",
    "CodeRunExit",
    "CodeRunFileLimit",
    "CodeRunLoopBlock",
    "CodeRunTaskFailure",
    "SandboxCodeRunResult",
    "parse_code_run_result",
    "read_code_run_loop_block",
    "read_code_run_positions",
]
