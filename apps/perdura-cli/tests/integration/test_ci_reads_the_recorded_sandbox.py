"""The prepared-sandbox CI step reads the sandbox the installer recorded.

It finds the Instance from what `perdura status --json` prints and reads that
Instance's install-time runtime status record, without a running Host.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("cli.public")]

_CHECK = Path(".github/ci/checks/check_recorded_sandbox.py")


def _record(instance: Path, sandbox_status: str) -> None:
    instance.mkdir(parents=True)
    (instance / "runtime_status.json").write_text(
        json.dumps(
            {
                "status": "ok" if sandbox_status == "ok" else "incomplete",
                "core_installed": True,
                "checks": [
                    {"name": "core", "status": "ok"},
                    {"name": "sandbox", "status": sandbox_status},
                ],
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("sandbox_status", "accepted"), [("ok", True), ("failed", False)]
)
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Runs the prepared perdura CLI's status and the checked-in CI check script against a scratch HOME and Instance; neither installs anything.",
)
async def test_the_ci_check_reads_the_sandbox_recorded_for_the_status_instance(
    tmp_path: Path, sandbox_status: str, accepted: bool
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance = tmp_path / "instance"
    _record(instance, sandbox_status)
    environment = subprocess_environment(
        HOME=str(home), PERDURA_INSTANCE_DIR=str(instance)
    )

    status = await anyio.run_process(
        [sys.executable, "-m", "perdura", "status", "--json"],
        env=environment,
        check=False,
    )
    assert status.returncode == 0, status.stderr.decode()
    status_output = tmp_path / "prepared-status.json"
    status_output.write_bytes(status.stdout)
    assert json.loads(status.stdout)["instance_dir"] == str(instance)

    checked = await anyio.run_process(
        [sys.executable, str(_CHECK), str(status_output)],
        env=environment,
        check=False,
    )

    assert (checked.returncode == 0) is accepted, checked.stderr.decode()
    reported = (checked.stdout if accepted else checked.stderr).decode()
    assert f'"status": "{sandbox_status}"' in reported
