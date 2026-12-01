"""A process registry and the session Host share one pytest-asyncio loop."""

from __future__ import annotations

import sys

import anyio
import pytest
from helpers.http_sdk_lane_app import LaneHost, headers
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)

_PYTHON = sys.executable


@pytest.mark.asyncio(loop_scope="session")
async def test_session_host_and_process_registry_return_on_one_loop(
    host: LaneHost,
    process_registry: ProcessRegistry,
) -> None:
    """PRT-ONE-LOOP: one node uses the session Host and a process registry."""
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        health = await host.http.get(
            "/ui-api/v1/health",
            headers=headers("registry-loop-health"),
        )
        if health.status_code != 200:
            raise RuntimeError(
                "test_process_registry_shares_host_loop: host health failed; "
                f"status={health.status_code} body={health.text!r}"
            )
        process = await ManagedProcess.spawn(
            (_PYTHON, "-c", "raise SystemExit(0)"),
            kind=ManagedProcessKind.COMPUTE,
            registry=process_registry,
        )
        returncode = await process.wait()
        await process.finalize()
    assert returncode == 0
    assert process.returncode == 0


pytestmark = pytest.mark.contract_family("runtime.shell")
