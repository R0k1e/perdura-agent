"""An interrupted CodeRun states how its sandbox process ended.

The Agent reads the detail in its next request; a process killed by a signal
names that signal, and neither the crash's own message nor its stderr reaches
the Agent.
"""

from __future__ import annotations

import signal

from perdura.infra.runtime.execution.code_run_sandbox import (
    code_run_interruption_detail,
)
from perdura.kernel.execution.sandbox_errors import SandboxCrashError


def test_a_signal_death_names_its_signal() -> None:
    detail = code_run_interruption_detail(
        SandboxCrashError(
            "Sandbox subprocess stopped\nstderr: /private/instance/secret",
            returncode=-signal.SIGKILL,
        )
    )

    assert signal.SIGKILL.name in detail
    assert "/private/instance" not in detail


def test_an_exit_states_its_status() -> None:
    detail = code_run_interruption_detail(
        SandboxCrashError("Sandbox subprocess stopped", returncode=3)
    )

    assert "status 3" in detail


def test_an_unknown_ending_says_so() -> None:
    detail = code_run_interruption_detail(
        SandboxCrashError("Sandbox subprocess stopped", returncode=None)
    )

    assert "not known" in detail
