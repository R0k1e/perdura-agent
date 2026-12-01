"""A Host whose Chromium executable is absent declares no browser to the Agent.

The Playwright release pins one Chromium revision. These compose the real Host
over a temporary instance and a temporary Playwright browsers directory, so the
revision the release names is simply not installed there, and read the Tool
catalog the Host declares through its public endpoint.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
    SubprocessPlaywrightRuntimeProbe,
)
from playwright.async_api import async_playwright

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_BROWSER_ROOT_NODE = "browser"


def _index_by_id(nodes: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    found: dict[str, dict[str, object]] = {}
    for node in nodes:
        node_id = node["node_id"]
        assert isinstance(node_id, str)
        found[node_id] = node
        children = node["children"]
        assert isinstance(children, list)
        found.update(_index_by_id(children))
    return found


async def _declared_tool_nodes(store_root: Path) -> dict[str, dict[str, object]]:
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=transport,
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            response = await client.get("/ui-api/v1/plugins/tools")
    assert response.status_code == 200, response.text
    return _index_by_id(response.json())


async def _install_a_stand_in_executable(browsers_path: Path) -> None:
    async with async_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
    executable.parent.mkdir(parents=True)
    executable.write_text("", encoding="utf-8")


async def test_a_missing_chromium_executable_withdraws_the_browser_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browsers_path = tmp_path / "browsers"
    browsers_path.mkdir()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers_path))

    declared = await _declared_tool_nodes(tmp_path / "instance")

    assert _BROWSER_ROOT_NODE not in declared
    assert "man" in declared


async def test_a_successful_launch_probe_leaves_the_browser_module_declared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browsers_path = tmp_path / "browsers"
    browsers_path.mkdir()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers_path))
    await _install_a_stand_in_executable(browsers_path)

    monkeypatch.setattr(
        SubprocessPlaywrightRuntimeProbe,
        "probe",
        lambda self: PlaywrightProbeResult(
            status=PlaywrightProbeStatus.OK,
            package_version="test",
            executable_path="/verified/chromium",
            reason=None,
        ),
    )
    declared = await _declared_tool_nodes(tmp_path / "instance")

    assert _BROWSER_ROOT_NODE in declared


async def test_a_broken_chromium_executable_withdraws_the_browser_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browsers_path = tmp_path / "browsers"
    browsers_path.mkdir()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers_path))
    await _install_a_stand_in_executable(browsers_path)

    declared = await _declared_tool_nodes(tmp_path / "instance")

    assert _BROWSER_ROOT_NODE not in declared
    assert "man" in declared


async def test_hosts_reuse_only_a_success_for_an_unchanged_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browsers_path = tmp_path / "memo-browsers"
    browsers_path.mkdir()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers_path))
    await _install_a_stand_in_executable(browsers_path)
    async with async_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
    launches: list[tuple[str, ...]] = []
    success = PlaywrightProbeResult(
        status=PlaywrightProbeStatus.OK,
        package_version=version("playwright"),
        executable_path=str(executable),
        reason=None,
    )

    probe_result = success

    def launch(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        launches.append(tuple(args))
        return subprocess.CompletedProcess(args, 0, probe_result.model_dump_json(), "")

    def intercept[**Params, Result](
        delegate: Callable[Params, Result],
    ) -> Callable[Params, Result | subprocess.CompletedProcess[str]]:
        def selected_launch(
            *args: Params.args, **kwargs: Params.kwargs
        ) -> Result | subprocess.CompletedProcess[str]:
            command = args[0] if args else kwargs.get("args")
            if isinstance(command, (list, tuple)) and (
                "perdura.infra.setup.playwright_runtime_probe" in command
            ):
                words: list[str] = []
                for word in command:
                    assert isinstance(word, str)
                    words.append(word)
                return launch(words)
            return delegate(*args, **kwargs)

        return selected_launch

    monkeypatch.setattr(subprocess, "run", intercept(subprocess.run))
    for index in range(2):
        declared = await _declared_tool_nodes(tmp_path / f"memo-instance-{index}")
        assert _BROWSER_ROOT_NODE in declared
    assert len(launches) == 1
    executable.write_text("replaced", encoding="utf-8")
    declared = await _declared_tool_nodes(tmp_path / "changed-instance")
    assert _BROWSER_ROOT_NODE in declared
    assert len(launches) == 2
    # Diagnosis remains a fresh launch even after a successful Host check.
    await anyio.to_thread.run_sync(SubprocessPlaywrightRuntimeProbe().probe)
    assert len(launches) == 3
    monkeypatch.setenv("PLAYWRIGHT_TEST_PROBE_IDENTITY", "failed-runtime")
    probe_result = success.model_copy(
        update={"status": PlaywrightProbeStatus.FAILED, "reason": "launch failed"}
    )
    for index in range(2):
        declared = await _declared_tool_nodes(tmp_path / f"failed-instance-{index}")
        assert _BROWSER_ROOT_NODE not in declared
    assert len(launches) == 5
    probe_result = success
    declared = await _declared_tool_nodes(tmp_path / "repaired-instance")
    assert _BROWSER_ROOT_NODE in declared
    assert len(launches) == 6

    monkeypatch.setenv("PLAYWRIGHT_TEST_PROBE_IDENTITY", "concurrent-runtime")
    observed: list[PlaywrightProbeResult] = []

    async def demand() -> None:
        result = await anyio.to_thread.run_sync(
            SubprocessPlaywrightRuntimeProbe(reuse_success=True).probe
        )
        observed.append(result)

    async with anyio.create_task_group() as tasks:
        for _ in range(4):
            tasks.start_soon(demand)
    assert [result.status for result in observed] == [PlaywrightProbeStatus.OK] * 4
    assert len(launches) == 7
