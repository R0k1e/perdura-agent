"""A healthy `perdura start` prints only the console lines the usage guide names.

The guide promises the Dashboard address, that the listener is loopback-only,
one line each for the process boundary, remote access and the browser module,
and the ready marker. Internals of startup are `DEBUG`. The console is for
people, so a line carries a correlation field only when it has a value.
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from helpers.fake_tailscale import install_tailscale
from helpers.queued_inference import reserve_local_port
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

pytestmark = pytest.mark.usefixtures("dashboard_release_input")

# The emitting function of every console record a healthy start may print at
# INFO: the guide's lines, the ready marker and the stop that --check-and-stop
# performs.
_DOCUMENTED_EMITTERS = frozenset(
    {
        "perdura.bootstrap.http_server:log_bind_selection",
        "perdura.bootstrap.http_server:stop_when_finished",
        "perdura.bootstrap.http_server:open_host_server_state",
        "perdura.api.http.host.lifespan:host_http_lifespan",
        "perdura.infra.runtime.sandbox.process_boundary_resolver:resolve",
        "perdura.infra.runtime.sandbox.process_boundary_resolver:record_task_network_environment",
        "perdura.infra.transport.remote_access.access:log_remote_access_prerequisite",
        "perdura.bootstrap.host_runtime_services:log_browser_module_state",
    }
)
_REQUIRED_EMITTERS = _DOCUMENTED_EMITTERS - {
    "perdura.bootstrap.http_server:stop_when_finished",
    "perdura.bootstrap.http_server:open_host_server_state",
    # Printed only where the platform decided something to state (macOS).
    "perdura.infra.runtime.sandbox.process_boundary_resolver:record_task_network_environment",
}
_CORRELATION_FIELDS = (
    "request_id",
    "trace_id",
    "span_id",
    "context_id",
    "run_id",
    "step_id",
    "operation_id",
)


def _start(instance: Path) -> tuple[int, str]:
    async def run() -> tuple[int, str]:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            completed = await anyio.run_process(
                (
                    sys.executable,
                    "-m",
                    "perdura",
                    "--instance",
                    str(instance),
                    "start",
                    "--no-open",
                    "--check-and-stop",
                ),
                env=host_subprocess_environment(
                    PERDURA_DASHBOARD_PORT=str(reserve_local_port())
                ),
                check=False,
            )
        return completed.returncode, completed.stderr.decode()

    return anyio.run(run)


def test_a_healthy_start_prints_only_the_documented_info_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_tailscale(tmp_path / "bin", monkeypatch)
    (tmp_path / "bin" / "state.in").touch()
    returncode, stderr = _start(tmp_path / "instance")
    assert returncode == 0, stderr

    info_emitters: list[str] = []
    for line in stderr.splitlines():
        parts = line.split(" | ", 2)
        if len(parts) != 3 or parts[1].strip() != "INFO":
            continue
        source = parts[2].split(" - ", 1)[0]
        info_emitters.append(source.rsplit(":", 1)[0])
        # Empty correlation fields are omitted on the console.
        for field in _CORRELATION_FIELDS:
            assert f"{field}=-" not in line, line

    assert set(info_emitters) <= _DOCUMENTED_EMITTERS, stderr
    assert _REQUIRED_EMITTERS <= set(info_emitters), stderr
