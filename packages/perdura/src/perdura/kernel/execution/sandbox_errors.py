"""Sandbox subprocess crash signalling.

``SandboxCrashError`` is raised by the sandbox adapter when the subprocess exits
unexpectedly. Cross-boundary sandbox and syscall contracts live in
``perdura.abi.execution``.
"""

from __future__ import annotations

from signal import Signals

from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepExecutionRecord,
)
from perdura.kernel.run.failure import RunFailureClaimOrigin


class WorkspaceFolderMissing(FileNotFoundError):
    """The existing Host folder a workspace works in is not there.

    Perdura never creates such a folder, so an execution cannot start in it
    until the person puts it back.
    """


class SandboxCrashError(RuntimeError):
    """Raised when the sandbox subprocess exits unexpectedly.

    returncode: the subprocess exit code (negative means killed by signal).
    signal: optional explicit AgentSignal to use instead of inferring returncode.
    """

    def __init__(
        self,
        message: str,
        returncode: int | None = None,
        signal: AgentSignal | None = None,
        text_output: str = "",
        execution: StepExecutionRecord | None = None,
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.signal = signal
        self.text_output = text_output
        self.execution = execution


class SandboxUnreachable(SandboxCrashError):
    """The sandbox process exists but was held stopped, so the Host ended it."""


class SandboxComputeCeilingExceeded(SandboxCrashError):
    """The Step consumed a compute ceiling the Host installed around it.

    The process really did die, so this stays a crash and keeps the returncode,
    the spooled text output and the execution record every other crash carries.
    What it does not share is the cause: nothing about the sandbox went wrong,
    the program inside it asked for more than its ceiling allows, and a
    replacement sandbox would install the same ceiling and reach it again.

    The address-space ceiling already reports itself as an ordinary Step
    failure, because the ceiling surfaces there as a `MemoryError` inside the
    process rather than as a signal that kills it. The two ceilings mean one
    thing, so they answer `error_category` the same way.
    """


class SandboxExecDeadlineExceeded(SandboxCrashError):
    """The exec-step compute deadline expired before the sandbox replied.

    Raised only at `SandboxProcess.exec_block`'s own deadline site, after it
    has killed the subprocess with `reason="exec_step_deadline_expired"`.
    Nothing about the sandbox transport or subprocess misbehaved: the Agent's
    own code simply had not finished by the Step's compute deadline. A fresh
    sandbox attempting the same or corrected code can still finish in time,
    which is exactly what distinguishes this from a compute-ceiling crash
    (`SandboxComputeCeilingExceeded`): a replacement sandbox would install
    the same ceiling and reach it again. A dead subprocess
    (`SandboxCrashError`) is also Agent-correctable at the live Step
    boundary (SANDBOX-DEATH-001); this subclass remains the typed
    compute-deadline path.

    `LiveAgentStepExecution._run` catches this one concrete type locally and
    turns it into an Agent-correctable Step failure instead of letting it
    reach `task_fault_policy.py`'s unconditional `FAIL_TASK` mapping, mirroring
    the existing `RecordedStepInputFailed`/`CONTEXT_OVERFLOW` pattern
    (PROVIDER-OVERFLOW-002).

    Killing the subprocess before raising means the residency that ran this
    Step does not survive it, even though the Task does: `EXEC_DEADLINE_STEP_
    ERROR_LOCATION`/`_SUMMARY` below name the committed `StepError` signature
    this cause always produces, and `kernel.job.task_supervision_exec_
    deadline_recovery` reads that same signature to discard the now-dead
    residency between this Step and the next one, exactly as it would for any
    other durable-authority change (Runtime model, `TaskRuntimeResidency`).
    """


class TaskEnvironmentUnavailable(RuntimeError):
    """The Host could not make the Task environment a Task runs in.

    Nothing about the Task or its program went wrong: the shared build of the
    environment failed, stalled, or was reported failed by the process that
    held it. That is the Host's infrastructure, so it is not a crash of any
    sandbox and not a failure of the Agent's work, and a later attempt may find
    the environment built. `error_category` classifies it with the one fault the
    system-recovery restart replaces an attempt for.
    """


# EXEC-DEADLINE-RECOVERY-001 / SANDBOX-DEATH-002: each location and summary
# pair is read as one signature by two independent readers --
# the no-progress limit (category+location+summary, case-folded) and
# `task_supervision_exec_deadline_recovery` (category+location via
# `is_dead_residency_error`) -- so they carry no dynamic content (no
# submission token, deadline timestamp, returncode, pending-future list, or
# spooled text output). A Step that repeats this exact failure is recognised
# as the same observation by the first and eventually ends the Run at the
# no-progress limit; the second discards the
# residency the failure ran in exactly once per distinct Step regardless of
# how many times the signature repeats.
EXEC_DEADLINE_STEP_ERROR_LOCATION = "LiveAgentStepExecution.run.execute"
EXEC_DEADLINE_STEP_ERROR_SUMMARY = (
    "Sandbox execution did not complete before the Step's compute deadline. "
    "A Step does not wait or compute at length: wait across Steps on a Handle, "
    "a timer, or await suspend(), and run long computation as a uv process spawned "
    "from a Shell session, then wait on its Handle."
)
# A Step whose code was stopped at its compute deadline inside the live
# process. The category and summary are the deadline kill's; the location is
# its own, so `is_dead_residency_error` does not match it and the residency
# that still holds the Step's namespace is not replaced.
EXEC_DEADLINE_STOP_STEP_ERROR_LOCATION = "LiveAgentStepExecution.run.execute.stopped"
# SANDBOX-DEATH-002: one signature for a dead subprocess at start, prepare,
# or execute. The no-progress limit and the dead-residency tracker both
# read it, so it carries no returncode, pending-future list, or stderr.
SANDBOX_DEATH_STEP_ERROR_LOCATION = "LiveAgentStepExecution.run.sandbox"
SANDBOX_DEATH_STEP_ERROR_SUMMARY = (
    "The sandbox subprocess stopped before this Step finished."
)


def sandbox_death_statement(crash: SandboxCrashError) -> str:
    """What a dead sandbox states to its Agent: how the process ended.

    Built from the exit status alone. The crash's own message and the
    sandbox's stderr name Host internals, and what the code printed is the
    Step's recorded output, not part of this sentence.
    """

    return (
        f"{SANDBOX_DEATH_STEP_ERROR_SUMMARY} The process running this Step's "
        f"code ended early: {sandbox_process_ending(crash)}."
    )


def sandbox_process_ending(crash: SandboxCrashError) -> str:
    """How a dead sandbox process ended, from its exit status alone."""

    returncode = crash.returncode
    if returncode is None:
        ended = "it stopped answering and its exit status is not known"
    elif returncode < 0:
        try:
            name = Signals(-returncode).name
        except ValueError:
            name = f"signal {-returncode}"
        ended = f"it was killed by {name} (exit status {returncode})"
    else:
        ended = f"it exited with status {returncode}"
        # A boundary launcher such as bwrap encodes its child's signal as
        # 128 + signal. Keep the actual status: an explicit exit with that
        # number is indistinguishable from the launcher's signal convention.
        try:
            name = Signals(returncode - 128).name
        except ValueError:
            pass
        else:
            ended += f" (128 + {name})"
    return ended


def exec_deadline_statement(compute_deadline_seconds: float) -> str:
    """What a compute-deadline kill states to its Agent: the bound that applied."""

    return (
        f"This Step's code was stopped at its compute deadline of "
        f"{compute_deadline_seconds:g} seconds."
    )


def exec_deadline_stop_statement(raised: str, compute_deadline_seconds: float) -> str:
    """What a deadline stop states to its Agent: the raise, and the bound.

    `raised` is the sandbox's own report of the exception, in the form it
    reports any uncaught one: the line and the exception's name and message.
    """

    return f"{raised} The compute deadline is {compute_deadline_seconds:g} seconds."


def is_exec_deadline_stop_error(error: StepError) -> bool:
    """True when the committed StepError is a stop that kept its process."""

    return (
        error.category is ErrorCategory.RESOURCE_EXHAUSTED
        and error.location.strip().casefold()
        == EXEC_DEADLINE_STOP_STEP_ERROR_LOCATION.strip().casefold()
    )


def is_dead_residency_error(error: StepError) -> bool:
    """True when the committed StepError means the sandbox process is gone.

    The idle-residency tracker unloads on this predicate, so it matches the
    exec-deadline signature and the sandbox-death signature and nothing else.
    """

    location = error.location.strip().casefold()
    if (
        error.category is ErrorCategory.RESOURCE_EXHAUSTED
        and location == EXEC_DEADLINE_STEP_ERROR_LOCATION.strip().casefold()
    ):
        return True
    return (
        error.category is ErrorCategory.SANDBOX_FAILED
        and location == SANDBOX_DEATH_STEP_ERROR_LOCATION.strip().casefold()
    )


def error_category(error: BaseException) -> ErrorCategory:
    """Say what kind of thing went wrong, for every producer of a Step failure.

    The distinction the runtime acts on is whether the sandbox died or the
    program running inside it was wrong: only the first is worth replacing the
    execution attempt for, because a fresh sandbox would fail the second one
    identically.
    """

    if isinstance(error, PermissionDeniedError | PermissionUnavailableError):
        return ErrorCategory.POLICY_DENIED
    if isinstance(error, WorkspaceFolderMissing):
        return ErrorCategory.WORKSPACE_FOLDER_MISSING
    if isinstance(error, SandboxComputeCeilingExceeded):
        return ErrorCategory.EXECUTION_FAILED
    if isinstance(error, SandboxExecDeadlineExceeded):
        return ErrorCategory.RESOURCE_EXHAUSTED
    if isinstance(error, TaskEnvironmentUnavailable):
        return ErrorCategory.SANDBOX_FAILED
    if isinstance(error, SandboxCrashError):
        return ErrorCategory.SANDBOX_FAILED
    return ErrorCategory.EXECUTION_FAILED


def runtime_failure_limit(error: BaseException) -> RunLimit | None:
    """The declared limit a Task-ending exception reached, if it is one.

    A compute ceiling and a Step compute deadline are limits the Host declared
    and the Step reached; every other exception that ends a Task from the
    runtime's side is a fault.
    """

    if isinstance(error, SandboxComputeCeilingExceeded):
        return RunLimit.COMPUTE_CEILING
    if isinstance(error, SandboxExecDeadlineExceeded):
        return RunLimit.STEP_COMPUTE_DEADLINE
    return None


def runtime_failure_origin(error: BaseException) -> RunFailureClaimOrigin:
    """Say which runtime ending a Task-ending exception is."""

    if runtime_failure_limit(error) is not None:
        return RunFailureClaimOrigin.SYSTEM_LIMIT
    return RunFailureClaimOrigin.SYSTEM_TERMINAL


__all__ = [
    "EXEC_DEADLINE_STEP_ERROR_LOCATION",
    "EXEC_DEADLINE_STEP_ERROR_SUMMARY",
    "EXEC_DEADLINE_STOP_STEP_ERROR_LOCATION",
    "SANDBOX_DEATH_STEP_ERROR_LOCATION",
    "SANDBOX_DEATH_STEP_ERROR_SUMMARY",
    "SandboxComputeCeilingExceeded",
    "SandboxCrashError",
    "SandboxExecDeadlineExceeded",
    "SandboxUnreachable",
    "TaskEnvironmentUnavailable",
    "WorkspaceFolderMissing",
    "error_category",
    "exec_deadline_statement",
    "exec_deadline_stop_statement",
    "is_dead_residency_error",
    "is_exec_deadline_stop_error",
    "runtime_failure_limit",
    "runtime_failure_origin",
    "sandbox_death_statement",
    "sandbox_process_ending",
]
