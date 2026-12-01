"""Inference test support for killing a live Run sandbox during a request."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import psutil
import yaml
from perdura.infra.config.paths import instance_config_path

from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
)

# process_launch starts the sealed interpreter as
# ``python -I -S <site>/perdura/infra/runtime/sandbox/isolated_bootstrap.py``.
# Constructor, bwrap and sandbox-exec carry that payload later in their own
# argv. The venv probe is ``python -I -S -c`` and is not this process.
_ISOLATED_BOOTSTRAP_ENTRY = (
    "perdura",
    "infra",
    "runtime",
    "sandbox",
    "isolated_bootstrap.py",
)

TRIVIAL_STEP = execute_python_turn(
    "Reporting that the runtime is reachable.",
    'return {"reachable": True}',
)
RECORD_PROGRESS = execute_python_turn(
    "Recording durable progress so a second Step follows.",
    'progress_marker = "the first Step settled on a live sandbox"',
)

_FIRST_INFERENCE = 1
_SECOND_INFERENCE = 2
PROVIDER_HOLD_AFTER_THE_KILL_SECONDS = 2.0


def write_runtime_overlay(store_root: Path, runtime: dict[str, object]) -> None:
    """Write the explicit runtime settings used by a test scenario.

    The scenario kills the Task's one sandbox from outside, so its Host keeps
    no spare: an unbound spare is a second sandbox interpreter the kill could
    not tell from the Task's.
    """

    security = runtime.get("security", {})
    if not isinstance(security, dict):
        raise TypeError("runtime.security must be a mapping")
    runtime = {**runtime, "security": {"sandbox_spare_processes": 0, **security}}
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump({"runtime": runtime}, sort_keys=True),
        encoding="utf-8",
    )


def step_execution_overlay(
    *,
    operation_timeout_seconds: float,
    max_steps_without_progress: int = 3,
    max_system_recovery_restarts: int | None = None,
) -> dict[str, object]:
    """Build an explicit Step budget and recovery policy for a test Run."""

    step_execution: dict[str, object] = {
        "runtime_operation_timeout_seconds": operation_timeout_seconds,
        "decision_phase_timeout_seconds": operation_timeout_seconds,
        "max_steps_without_progress": max_steps_without_progress,
        "max_kernel_recovery_attempts": 0,
    }
    if max_system_recovery_restarts is not None:
        step_execution["max_system_recovery_restarts"] = max_system_recovery_restarts
    return {"step_execution": step_execution}


@dataclass(frozen=True)
class KillSchedule:
    """Select the inference request during which the sandbox is killed."""

    description: str
    matches: Callable[[int], bool]


KILL_ON_THE_SECOND_REQUEST = KillSchedule(
    description="the second provider request",
    matches=lambda request: request == _SECOND_INFERENCE,
)
KILL_ON_EVERY_REQUEST_AFTER_THE_FIRST = KillSchedule(
    description="every provider request after the first",
    matches=lambda request: request > _FIRST_INFERENCE,
)


def _is_executed_isolated_bootstrap(cmdline: Sequence[str]) -> bool:
    """Whether this argv is the live interpreter, not a wrapper holding it."""

    if len(cmdline) < 4 or (cmdline[1], cmdline[2]) != ("-I", "-S"):
        return False
    entry = Path(cmdline[3])
    return entry.parts[-len(_ISOLATED_BOOTSTRAP_ENTRY) :] == _ISOLATED_BOOTSTRAP_ENTRY


def _sandbox_processes() -> tuple[psutil.Process, ...]:
    """Return live sandbox interpreters descended from this test."""

    found: list[psutil.Process] = []
    for child in psutil.Process(os.getpid()).children(recursive=True):
        try:
            cmdline = child.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if _is_executed_isolated_bootstrap(cmdline):
            found.append(child)
    return tuple(found)


def _kill_the_sandbox_externally() -> int:
    """Kill the live sandbox from the provider thread, outside runtime control."""

    processes = _sandbox_processes()
    if len(processes) != 1:
        raise AssertionError(
            "sandbox-kill test expected exactly one live sandbox subprocess; "
            f"found={len(processes)} pids={[process.pid for process in processes]!r}"
        )
    sandbox = processes[0]
    pid = sandbox.pid
    sandbox.kill()
    return pid


class SandboxKillingInferenceServer(QueuedInferenceServer):
    """Kill the live sandbox while holding an inference request open."""

    def __init__(
        self,
        responses: Sequence[ScriptedTurn],
        *,
        kills: KillSchedule,
        hold_seconds: float,
    ) -> None:
        super().__init__(responses)
        self.kills_on = kills
        self._hold_seconds = hold_seconds
        self.kill_attempted = threading.Event()
        self.kills = 0
        self.killed_pids: list[int] = []
        self.kill_failure: str | None = None

    def _select_response(self) -> ScriptedTurn:
        content = super()._select_response()
        if not self.kills_on.matches(self.request_count):
            return content
        try:
            self.killed_pids.append(_kill_the_sandbox_externally())
            self.kills += 1
        except (AssertionError, psutil.Error) as error:
            self.kill_failure = f"{type(error).__name__}: {error}"
            return content
        finally:
            self.kill_attempted.set()
        time.sleep(self._hold_seconds)
        return content
