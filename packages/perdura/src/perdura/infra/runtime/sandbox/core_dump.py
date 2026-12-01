"""Core-dump capture on the sandbox's own death path.

Everything here runs while the process is dying, so nothing here may raise: a
writer that fails while handling a crash replaces a diagnosable death with an
undiagnosable one. The dump is written to the Task's runtime root rather than
sent over the ZMQ bus, because the bus may be exactly what failed.
"""

from __future__ import annotations

import builtins
import os
import signal
import time
import traceback
import types
from pathlib import Path
from typing import Final

from loguru import logger
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.observation_render import build_value_excerpt
from perdura.kernel.execution.termination import CoreDump, core_dump_path
from perdura.primitive.identities import StepSeq

# Captured before ``install_patches`` replaces the confinement-checked file
# surfaces. The dump is runtime-owned evidence written into the runtime-owned
# tree, which the process boundary keeps writable at every agent access level.
_REAL_OPEN: Final = builtins.open
_REAL_REPLACE: Final = os.replace


def _catchable_death_signals() -> dict[int, AgentSignal]:
    """Map the signals a dying sandbox can still observe onto their identity.

    ``SIGKILL`` cannot run a handler and ``SIGSEGV`` may leave the interpreter
    damaged enough that serialising would lose the original cause too.
    """
    declared = {"SIGXCPU": AgentSignal.SIGXCPU, "SIGABRT": AgentSignal.SIGABRT}
    installed: dict[int, AgentSignal] = {}
    for name, agent_signal in declared.items():
        member = signal.Signals.__members__.get(name)
        if member is not None:
            installed[int(member)] = agent_signal
    return installed


_DEATH_SIGNALS: Final = _catchable_death_signals()


def install_core_dump_signal_handlers(ctx: SandboxProcessContext) -> None:
    """Install the catchable-death handlers that dump this Task's own frame."""

    def _on_death_signal(signum: int, frame: types.FrameType | None) -> None:
        # No further Python handler may run: the process is committed to dying
        # by this signal, and a second delivery during the write must not
        # re-enter the writer.
        for installed in _DEATH_SIGNALS:
            signal.signal(installed, signal.SIG_DFL)
        if ctx.in_agent_exec:
            _write_core_dump(
                ctx,
                exit_signal=_DEATH_SIGNALS[signum],
                reason=(
                    "core_dump: the sandbox process was terminated while running "
                    f"agent code; signal={signal.Signals(signum).name}"
                ),
                rendered_traceback=(
                    "".join(traceback.format_stack(frame))
                    if frame is not None
                    else None
                ),
            )
        os.kill(os.getpid(), signum)

    for signum in _DEATH_SIGNALS:
        signal.signal(signum, _on_death_signal)


def _write_core_dump(
    ctx: SandboxProcessContext,
    *,
    exit_signal: AgentSignal,
    reason: str,
    rendered_traceback: str | None,
) -> None:
    try:
        _write_core_dump_artifact(
            ctx,
            exit_signal=exit_signal,
            reason=reason,
            rendered_traceback=rendered_traceback,
        )
    except Exception as error:
        logger.debug(
            "[core_dump] failed to persist the core dump "
            f"runtime_identity={ctx.runtime_identity!r} step_index={ctx.current_step_index!r} "
            f"error={type(error).__name__}: {error}"
        )


def _write_core_dump_artifact(
    ctx: SandboxProcessContext,
    *,
    exit_signal: AgentSignal,
    reason: str,
    rendered_traceback: str | None,
) -> None:
    step_index = ctx.current_step_index
    if step_index is None:
        raise RuntimeError(
            "core_dump._write_core_dump_artifact: no Step is executing, so there "
            f"is no agent frame to describe; runtime_identity={ctx.runtime_identity!r} "
            f"exit_signal={exit_signal.name}"
        )
    if ctx.run_id is None:
        raise RuntimeError("A core dump requires the executing native Run identity")
    dump = CoreDump(
        run_id=ctx.run_id,
        exit_signal=exit_signal,
        step_seq=StepSeq(int(step_index)),
        reason=reason,
        traceback=rendered_traceback,
        locals_snapshot=_locals_snapshot(ctx),
        last_syscalls=tuple(ctx.recent_syscalls),
        timestamp=time.time(),
    )
    target = core_dump_path(
        Path(ctx.runtime_artifacts_root),
        ctx.runtime_identity,
    )
    temporary = target.with_suffix(".json.tmp")
    with _REAL_OPEN(temporary, "w", encoding="utf-8") as stream:
        stream.write(dump.model_dump_json(indent=2) + "\n")
    _REAL_REPLACE(temporary, target)
    logger.debug(f"[core_dump] wrote {target} exit_signal={exit_signal.name}")


def _locals_snapshot(ctx: SandboxProcessContext) -> dict[str, str]:
    namespace = ctx.namespace_ref
    if namespace is None:
        return {}
    value_limit = int(ctx.patch["max_var_value_len"])
    return {
        name: build_value_excerpt(value, value_limit)
        for name, value in namespace.durable_items().items()
    }


__all__ = [
    "install_core_dump_signal_handlers",
]
