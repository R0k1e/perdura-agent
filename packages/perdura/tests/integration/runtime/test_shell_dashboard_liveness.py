"""Observe the served Host loop while a workspace Agent uses shell sessions."""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.grounded_work_prelude import (
    CLOSE_GROUNDED_WORK_PROGRAM,
    grounded_programs,
)
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.sdk import Client

pytestmark = pytest.mark.contract_family("runtime.shell")

# Each reuse probe is read only after the Work wait has seen it settle: an
# Agent Step's get() waits five seconds and then refuses, and a loaded machine
# can take longer than that to launch a process.
_SPAWN_PROGRAM = execute_python_turn(
    "Exercise shell session cancellation, then wait for each reuse probe.",
    """probes = []
for index in range(4):
    session = await shell.new_session()
    running = await session.spawn(["sleep", "30"], timeout=None)
    cancelled = await running.cancel()
    assert cancelled["status"] == "cancelled"
    probes.append((session, await session.spawn(["bash", "-c", "ps -p $$"])))
await scenario_work.wait([probe for _, probe in probes])
await suspend()""",
)

_READ_PROGRAM = execute_python_turn(
    "Read each settled reuse probe and close its session.",
    """reuse_exit_codes = []
for session, probe in probes:
    reuse_exit_codes.append((await probe.get())["exit_code"])
    await session.state()
    await session.close()""",
)

# The Run's result is what the reads saw, so a failed Step anywhere before it
# leaves nothing to return rather than a scripted success.
_RETURN_PROGRAM = execute_python_turn(
    "Returning what the reuse probes saw.", "return reuse_exit_codes"
)

_PROGRAMS = grounded_programs(
    _SPAWN_PROGRAM, _READ_PROGRAM, CLOSE_GROUNDED_WORK_PROGRAM, _RETURN_PROGRAM
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "measure",
    [
        pytest.param(False, id="events"),
        pytest.param(True, marks=pytest.mark.performance, id="budget"),
    ],
)
async def test_shell_sessions_keep_dashboard_stream_responsive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    pytestconfig: pytest.Config,
    measure: bool,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    debug = pytestconfig.getini("asyncio_debug")
    if debug:
        monkeypatch.setenv("PERDURA_LOOP_WATCHDOG_STALL_SECONDS", "0.25")
    instance = tmp_path / "instance"
    async with scripted_inference(instance, monkeypatch, _PROGRAMS):
        app = create_test_http_app(instance)
        async with (
            app.router.lifespan_context(app),
            serve_http_app(app) as base_url,
            Client.connect(base_url, token=http_app_token(app)) as client,
            served_app_client(base_url, token=http_app_token(app)) as dashboard,
            dashboard.stream("GET", "/ui-api/v1/projections/events") as stream,
        ):
            stream.raise_for_status()
            assert stream.headers["content-type"].startswith("text/event-stream")
            lines = stream.aiter_lines()
            assert await anext(lines) == "event: full_refresh"
            loop = asyncio.get_running_loop()
            loop.set_debug(debug)
            interval = 0.02
            max_lag = 0.0

            async def observe(*, task_status: anyio.abc.TaskStatus[None]) -> None:
                nonlocal max_lag
                task_status.started()
                while True:
                    due = loop.time() + interval
                    await anyio.sleep(interval)
                    max_lag = max(max_lag, loop.time() - due)

            async with anyio.create_task_group() as tasks:
                if measure:
                    await tasks.start(observe)
                try:
                    run = await execute_agent_program(
                        client,
                        "Exercise shell sessions",
                        sandbox=SandboxMode.FULL_ACCESS,
                    )
                    assert run.output == [0, 0, 0, 0], run.output
                    async for line in lines:
                        if line == "event: changed":
                            break
                    else:
                        pytest.fail(
                            "Dashboard stream ended before the workspace change"
                        )
                finally:
                    tasks.cancel_scope.cancel()

            if measure:
                with (
                    Path(__file__).resolve().parents[5]
                    / "tools/perdura_development/config/budgets.toml"
                ).open("rb") as stream:
                    limit = tomllib.load(stream)["shell_dashboard"][
                        "max_loop_lag_seconds"
                    ]
                record_property("max_host_loop_lag_seconds", max_lag)
                print(f"shell_dashboard max_loop_lag={max_lag:.6f}s limit={limit:.6f}s")
                assert max_lag < limit
