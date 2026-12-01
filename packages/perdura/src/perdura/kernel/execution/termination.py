"""Diagnostic artifact a sandbox leaves behind when its agent exits abnormally."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.agent_signal import AgentSignal
from perdura.primitive.identities import OperationId, RunId, StepSeq
from pydantic import BaseModel, ConfigDict

CORE_DUMP_SYSCALL_HISTORY = 20
"""How many of the most recent syscalls a dump retains."""


class RecordedSyscall(BaseModel):
    """One syscall the dying sandbox had issued, identified but not reproduced.

    Arguments are deliberately absent: they are unbounded in size and are the
    most likely place in the whole record for a credential to sit.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    operation_id: OperationId
    reached_terminal_outcome: bool


class CoreDump(BaseModel):
    """Structured diagnostic snapshot produced when an agent exits abnormally.

    Every field is captured by the dying process itself, so ``locals_snapshot``
    and ``traceback`` are the state at the raise or signal site rather than an
    approximation reconstructed afterwards.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    exit_signal: AgentSignal
    step_seq: StepSeq
    reason: str
    traceback: str | None
    locals_snapshot: dict[str, str]
    last_syscalls: tuple[RecordedSyscall, ...]
    timestamp: float


def core_dump_path(runtime_root: Path, runtime_identity: str) -> Path:
    """Return one sandbox residency's dump path in its runtime artifact root."""

    if (
        not runtime_identity
        or runtime_identity in {".", ".."}
        or any(character in runtime_identity for character in ("/", "\\", "\x00"))
    ):
        raise ValueError("Sandbox runtime identity must be one path segment")
    return (
        runtime_root
        / "core-dumps"
        / runtime_identity
        / f"{runtime_identity}.core-dump.json"
    )


__all__ = [
    "CORE_DUMP_SYSCALL_HISTORY",
    "CoreDump",
    "RecordedSyscall",
    "core_dump_path",
]
