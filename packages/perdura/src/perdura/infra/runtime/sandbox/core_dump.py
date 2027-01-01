"""Core-dump capture on the sandbox's own death path.

Everything here runs while the process is dying, so nothing here may raise: a
writer that fails while handling a crash replaces a diagnosable death with an
undiagnosable one. The dump is written to the Task's runtime root rather than
sent over the sandbox's channel, because the channel may be exactly what failed.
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
from perdura.infra.runtime.sandbox.code_run_flow import last_code_to_run
from perdura.infra.runtime.sandbox.code_run_protocol import CODE_RUN_FILENAME_PREFIX
from perdura.infra.runtime.sandbox.process_state import (
    SandboxProcessContext,
    SubmissionScope,
)
from perdura.kernel.execution.observation_render import build_value_excerpt
from perdura.kernel.execution.termination import CoreDump, core_dump_path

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
    """Install the catchable-death handlers that dump the running CodeRun's frame."""

    def _on_death_signal(signum: int, frame: types.FrameType | None) -> None:
        # No further Python handler may run: the process is committed to dying
        # by this signal, and a second delivery during the write must not
        # re-enter the writer.
        for installed in _DEATH_SIGNALS:
            signal.signal(installed, signal.SIG_DFL)
        # The handler runs in whatever context the signal interrupted. Between
        # two turns of a CodeRun that is the event loop's own, which names no
        # CodeRun although the death interrupts every one that is running.
        interrupted = ctx.submission_scope()
        scope = interrupted if interrupted.in_agent_exec else last_code_to_run()
        if scope is not None:
            _write_core_dump(
                ctx,
                scope,
                exit_signal=_DEATH_SIGNALS[signum],
                reason=(
                    "core_dump: the sandbox process was terminated while running "
                    f"agent code; signal={signal.Signals(signum).name}"
                ),
                frame=frame,
            )
        os.kill(os.getpid(), signum)

    for signum in _DEATH_SIGNALS:
        signal.signal(signum, _on_death_signal)


def _write_core_dump(
    ctx: SandboxProcessContext,
    scope: SubmissionScope,
    *,
    exit_signal: AgentSignal,
    reason: str,
    frame: types.FrameType | None,
) -> None:
    try:
        _write_core_dump_artifact(
            ctx,
            scope,
            exit_signal=exit_signal,
            reason=reason,
            frame=frame,
        )
    except Exception as error:
        logger.debug(
            "[core_dump] failed to persist the core dump "
            f"runtime_identity={ctx.runtime_identity!r} code_run_id={scope.code_run_id!r} "
            f"error={type(error).__name__}: {error}"
        )


def _write_core_dump_artifact(
    ctx: SandboxProcessContext,
    scope: SubmissionScope,
    *,
    exit_signal: AgentSignal,
    reason: str,
    frame: types.FrameType | None,
) -> None:
    code_run_id = scope.code_run_id
    if code_run_id is None:
        raise RuntimeError(
            "core_dump._write_core_dump_artifact: no CodeRun is executing, so "
            "there is no agent frame to describe; "
            f"runtime_identity={ctx.runtime_identity!r} exit_signal={exit_signal.name}"
        )
    dump = CoreDump(
        context_id=ctx.context_id,
        code_run_id=code_run_id,
        exit_signal=exit_signal,
        reason=reason,
        traceback=_code_stack(scope, frame),
        locals_snapshot=_locals_snapshot(ctx),
        last_syscalls=tuple(scope.recent_syscalls),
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


def _code_stack(scope: SubmissionScope, frame: types.FrameType | None) -> str | None:
    """Render where the signal landed and, off the code's stack, where it waits."""
    landed = traceback.extract_stack(frame) if frame is not None else []
    rendered = "".join(traceback.format_list(landed)) or None
    if any(entry.filename.startswith(CODE_RUN_FILENAME_PREFIX) for entry in landed):
        return rendered
    waiting: list[tuple[types.FrameType, int]] = []
    awaited = scope.code_coroutine
    while isinstance(awaited, types.CoroutineType):
        if awaited.cr_frame is not None:
            waiting.append((awaited.cr_frame, awaited.cr_frame.f_lineno))
        awaited = awaited.cr_await
    if not waiting:
        return rendered
    code = "".join(traceback.StackSummary.extract(iter(waiting)).format())
    return f"The code waits at:\n{code}The signal arrived at:\n{rendered or ''}"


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
