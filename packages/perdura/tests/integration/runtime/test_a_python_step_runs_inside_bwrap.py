"""A Python Step runs inside the real bwrap boundary on a prepared Linux Host.

An unprepared Host stays a managed process under python confinement. Isolation
stays in force, so a missing bubblewrap is visible as degraded confinement
rather than a released boundary. On a Host prepared for the sandbox -- bubblewrap
installed and the namespace constructor in place -- this Step must report what
only the sandbox gives its own process: a private PID namespace, no_new_privs
and an installed seccomp filter.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    prepared_constructor_problem,
)

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.skipif(
        sys.platform != "linux", reason="bubblewrap is the Linux boundary"
    ),
]

_REPORT_OWN_PROCESS = execute_python_turn(
    "Reporting what this Step's process sees.",
    """import ctypes
import os
libc = ctypes.CDLL(None, use_errno=True)
report = {
    "seccomp": libc.prctl(21, 0, 0, 0, 0),
    "no_new_privs": libc.prctl(39, 0, 0, 0, 0),
    "pid": os.getpid(),
}""",
)

_RETURN_REPORT = execute_python_turn(
    "Returning the report.", return_expression("report")
)


@pytest.mark.anyio
async def test_a_python_step_reports_the_bwrap_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if shutil.which("bwrap") is None or prepared_constructor_problem() is not None:
        pytest.skip("This Host is not prepared for the Linux sandbox")
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(_REPORT_OWN_PROCESS, _RETURN_REPORT),
    ) as (client, _inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "report the Step boundary")

    report = run.output
    assert isinstance(report, dict), report
    # PR_GET_SECCOMP answers 2 under a filter; PR_GET_NO_NEW_PRIVS answers 1.
    assert report["seccomp"] == 2, report
    assert report["no_new_privs"] == 1, report
    # bwrap gives the Step a private PID namespace, so its own PID is small.
    assert report["pid"] < 100, report
