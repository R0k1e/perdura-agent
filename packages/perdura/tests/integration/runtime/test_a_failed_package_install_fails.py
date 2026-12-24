"""A package command whose installer fails is a failed Operation the Agent sees.

The installer is replaced at the Host's package command port by one that
answers as uv does when it cannot reach the index, so no network is used. The
Agent's own Step reads the Handle exactly as it would after a real install. A
test that reaches me.packages.install is an installation test by the local
gate's rule, so it runs in the hosted installation selection.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.package_runtime import PreparedPackageExecution
from perdura.abi.tool.results import ShellResult
from perdura.infra.runtime.sandbox.shell_runtime_ports import ManagedPackageCommands

_INSTALL = execute_python_turn(
    "Install pypdf and read the install.",
    """installing = me.packages.install("pypdf")
try:
    value = await installing
    report = {"raised": None, "keys": sorted(value)}
except OperationFailed as failure:
    report = {
        "raised": type(failure).__name__,
        "code": str(failure.error.code),
        "spec": failure.error.details.get("spec"),
        "exit_code": failure.error.details.get("exit_code"),
        "stderr_tail": failure.error.details.get("stderr_tail"),
        "sentence": failure.error.agent_sentence,
    }
""",
)
_RETURN_REPORT = execute_python_turn(
    "Return the install report.", return_expression("report")
)


def _installer_answering(result: ShellResult):
    async def answer(
        self: ManagedPackageCommands,
        prepared: PreparedPackageExecution,
        ctx: StepKernelCtx,
        *,
        operation_id: str,
    ) -> ShellResult:
        del self, prepared, ctx, operation_id
        return result

    return answer


async def _install_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: ShellResult
) -> object:
    monkeypatch.setattr(
        ManagedPackageCommands, "__call__", _installer_answering(result)
    )
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(_INSTALL, _RETURN_REPORT),
    ) as (client, _inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "install pypdf")
    return run.output


@pytest.mark.anyio
@pytest.mark.environment_install
async def test_an_install_the_installer_refuses_raises_its_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = "error: Request failed after 3 retries\n  Caused by: tls handshake eof"
    report = await _install_report(
        tmp_path, monkeypatch, ShellResult(stdout="", stderr=stderr, exit_code=2)
    )

    assert isinstance(report, dict)
    # get() raises because the Operation recorded a failure, not a value.
    assert report["raised"] == "OperationFailed"
    assert report["code"] == "runtime_package_failed"
    assert (report["spec"], report["exit_code"]) == ("pypdf", 2)
    stderr_tail = report["stderr_tail"]
    assert isinstance(stderr_tail, str)
    assert stderr_tail and stderr.endswith(stderr_tail)
    assert stderr_tail in str(report["sentence"])


@pytest.mark.anyio
@pytest.mark.environment_install
async def test_an_install_the_installer_completes_returns_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _install_report(
        tmp_path,
        monkeypatch,
        ShellResult(stdout="", stderr="Installed 1 package", exit_code=0),
    )

    assert report == {"raised": None, "keys": ["stderr", "stdout", "warning"]}


pytestmark = pytest.mark.contract_family("runtime.host")
