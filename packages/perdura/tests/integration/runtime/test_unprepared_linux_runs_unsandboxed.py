"""Linux without bwrap stays a managed process under python confinement.

The platform discovery seam also runs on macOS; it proves product wiring,
not Linux namespaces or AppArmor. The same boundary runs in the Linux CI job.
Shell success and a stored network denial are not this probe: isolation stays
in force, and network on is not a leaving.
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from helpers.http_app import read_test_context_steps
from helpers.queued_inference import execute_python_turn, written_report_return
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.infra.diagnostics.diagnostic_bundle_sandbox import (
    collect_diagnostic_bundle_sandbox,
)
from perdura.infra.runtime.sandbox import process_boundary_resolver
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
async def test_linux_without_bwrap_stays_a_managed_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnostic_runtime_cache: Path,
) -> None:
    """Expect a managed process, isolation_released false, and python confinement."""

    temporary = tmp_path / ("long-temporary-directory-" * 6)
    temporary.mkdir()
    monkeypatch.setenv("TMPDIR", str(temporary))
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    monkeypatch.setattr(
        process_boundary_resolver, "platform", SimpleNamespace(system=lambda: "Linux")
    )
    original_which = process_boundary_resolver.shutil.which
    monkeypatch.setattr(
        process_boundary_resolver,
        "shutil",
        SimpleNamespace(
            which=lambda command: None
            if command == "bwrap"
            else original_which(command),
        ),
    )
    program = execute_python_turn(
        "Record the unprepared Linux boundary.",
        "report = {'ran': True}\n" + written_report_return(),
    )
    measured: list[dict[str, object]] = []

    async def check_health(dashboard: httpx.AsyncClient) -> None:
        stats = await dashboard.get("/ui-api/v1/diagnostics/system")
        assert stats.status_code == 200, stats.text
        boundary = stats.json()["process_boundary"]
        assert boundary["kind"] == "managed_process"
        assert boundary["isolation_released"] is False
        assert boundary["file_enforcement"] == "degraded_python_only"
        initial = await dashboard.get("/ui-api/v1/health")
        assert initial.status_code == 200, initial.text
        initial_sandbox = next(
            item for item in initial.json()["items"] if item["id"] == "runtime.sandbox"
        )
        assert initial_sandbox["code"] == "bwrap_not_found"
        assert initial_sandbox["status"] == "failed"
        assert "No system sandbox" in str(initial_sandbox["message"])
        response = await dashboard.post(
            "/ui-api/v1/health/check", json={"profile": "runtime"}
        )
        assert response.status_code == 200, response.text
        sandbox = next(
            item for item in response.json()["items"] if item["id"] == "runtime.sandbox"
        )
        measured.append(sandbox)

    store_root = tmp_path / ("long-instance-directory-" * 6)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(program,),
        configure_dashboard=check_health,
        sandbox=SandboxMode.WORKSPACE_WRITE,
    ) as (client, _inference):
        # Shell success under a released boundary, and a stored none-rule
        # network denial, are not this probe.
        run = await execute_agent_program(
            client,
            "record the unprepared Linux boundary",
            sandbox=SandboxMode.WORKSPACE_WRITE,
        )
        report = await read_written_json_object(
            store_root,
            ContextId(run.context_id),
            context="unprepared linux",
        )
        assert report == {"ran": True}
        context_id = ContextId(run.context_id)
        steps = await read_test_context_steps(store_root, context_id)
        run_id = steps[0].run_id
        sandbox_diagnostics = collect_diagnostic_bundle_sandbox(
            store_root=store_root,
            context_id=str(context_id),
            run_id=str(run_id),
            attempt=1,
        )
        profile = next(
            item.content.decode()
            for item in sandbox_diagnostics.files
            if item.relative_path == "profile"
        )
        evidence = dict(
            line[2:].split("=", 1)
            for line in profile.splitlines()
            if line.startswith("# ") and "=" in line
        )
        assert evidence["sandbox_mode"] == "workspace-write"
        assert evidence["isolation_released"] == "False"
        assert evidence["degradation_code"] == "bwrap_not_found"
    [sandbox] = measured
    assert sandbox["status"] == "failed"
    assert sandbox["code"] == "bwrap_not_found"
    assert "No system sandbox" in str(sandbox["message"])
    assert sandbox["guide"] == "./scripts/install.sh --prepare-system"
