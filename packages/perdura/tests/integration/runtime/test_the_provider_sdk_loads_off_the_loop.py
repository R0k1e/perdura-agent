"""Provider preparation precedes request clocks and runs off the event loop."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Protocol, runtime_checkable

import anyio
import pytest
from helpers.http_app import open_test_http_client
from helpers.http_sdk_lane_app import headers, open_shared_lane_host
from helpers.queued_inference import (
    UNSTREAMED_ROUTE,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.deferred_bindings import DeferredLLMService
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.runtime.execution import live_step_execution
from perdura.infra.setup import provider_testing
from perdura.primitive.identities import ContextId


@pytest.mark.anyio
async def test_cold_provider_preparation_precedes_the_nonstream_decision_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    prepared = threading.Event()
    preparation_threads: list[int] = []
    loop_thread = threading.get_ident()
    minted: list[bool] = []
    original_init = DeferredLLMService.__init__
    original_deadline = live_step_execution.create_local_deadline

    def deferred(self, create):
        def gated():
            preparation_threads.append(threading.get_ident())
            entered.set()
            if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError("provider preparation was not released")
            service = create()
            prepared.set()
            return service

        original_init(self, gated)

    def deadline(seconds):
        minted.append(prepared.is_set())
        return original_deadline(seconds)

    monkeypatch.setattr(DeferredLLMService, "__init__", deferred)
    monkeypatch.setattr(live_step_execution, "create_local_deadline", deadline)
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Return.", "return 'prepared'"),),
        stream=False,
    ) as inference:
        async with open_test_http_client(root) as client:
            running = asyncio.create_task(execute_agent_program(client, "decide once"))
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    assert await anyio.to_thread.run_sync(
                        entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                assert minted == []
            finally:
                release.set()
                run = await running
            assert run.output == "prepared"
            assert inference.request_count == 1
    assert minted == [True]
    assert preparation_threads and all(
        thread != loop_thread for thread in preparation_threads
    )


@pytest.mark.anyio
@pytest.mark.parametrize("saved_default", [False, True])
async def test_setup_prepares_the_selected_provider_before_its_request_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_default: bool
) -> None:
    prepared = False
    minted: list[bool] = []
    original_init = DeferredLLMService.__init__
    original_deadline = provider_testing.create_local_deadline

    def deferred(self, create):
        def prepare():
            nonlocal prepared
            service = create()
            prepared = True
            return service

        original_init(self, prepare)

    def deadline(seconds):
        minted.append(prepared)
        return original_deadline(seconds)

    monkeypatch.setattr(DeferredLLMService, "__init__", deferred)
    monkeypatch.setattr(provider_testing, "create_local_deadline", deadline)
    with QueuedInferenceServer(("ready",)) as inference:
        async with open_shared_lane_host(tmp_path / "instance") as host:
            model = {
                "model_id": "prepared",
                "model_name": "prepared",
                "protocol": "openai",
                "api_base": f"http://127.0.0.1:{inference.port}{UNSTREAMED_ROUTE}/v1",
                "api_key": "test-key",  # pragma: allowlist secret - loopback fixture key
                "stream": False,
                "args": {},
            }
            if saved_default:
                saved = await host.http.post(
                    "/ui-api/v1/setup/config",
                    json={
                        "models": {"default_model_id": "prepared", "models": [model]}
                    },
                    headers=headers("preparation-config", "preparation-config-key"),
                )
                assert saved.status_code == 200
                response = await host.http.post(
                    "/ui-api/v1/setup/complete",
                    headers=headers("preparation-complete", "preparation-complete-key"),
                )
                assert response.status_code == 200
                assert response.json()["completed"] is True
            else:
                response = await host.http.post(
                    "/ui-api/v1/setup/provider/test",
                    json={"model_entry": model},
                    headers=headers("preparation-deadline", "preparation-deadline-key"),
                )
                assert response.status_code == 200
                assert response.json()["ok"] is True
            assert inference.request_count == 1
    assert prepared
    assert minted == [True]


@pytest.mark.anyio
async def test_a_host_without_a_configured_provider_prepares_no_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unused(self, create):
        raise AssertionError("an unconfigured provider service was constructed")

    monkeypatch.setattr(DeferredLLMService, "__init__", unused)
    async with open_test_http_client(tmp_path / "instance"):
        await anyio.sleep(0)


pytestmark = pytest.mark.contract_family("runtime.provider")


@pytest.mark.anyio
async def test_a_run_that_does_not_use_web_constructs_no_web_driver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load_module = PLUGIN_MODULE_LOADER.load_module

    def runtime_module(package: PluginModulePackage, module: str) -> ModuleType:
        if package.name == "tool-web":
            raise AssertionError("an unused web runtime module was requested")
        return load_module(package, module)

    monkeypatch.setattr(PLUGIN_MODULE_LOADER, "load_module", runtime_module)
    async with scripted_agent_host(
        store_root=tmp_path / "instance",
        monkeypatch=monkeypatch,
        responses=(
            execute_python_turn(
                "Return.",
                "import sys\nimport web\nreport = {'web_loaded': 'perdura.plugins.builtin.web.driver' in sys.modules, 'search_declared': 'search' in dir(web)}\n"
                + written_report_return(),
            ),
        ),
    ) as (client, inference):
        run = await execute_agent_program(client, "no web resources")
        assert run.output is True
        report = await read_written_json_object(
            tmp_path / "instance",
            ContextId(run.context_id),
            context="unused web",
        )
        assert report == {"web_loaded": False, "search_declared": True}
        assert inference.request_count == 1


@runtime_checkable
class _RetryCallable(Protocol):
    def __call__(self) -> str: ...


@pytest.mark.parametrize(
    "indirect", (False, True), ids=("module-import", "from-import")
)
def test_a_failed_import_does_not_poison_its_next_resolution(
    tmp_path: Path, indirect: bool
) -> None:
    marker = tmp_path / "retry-enabled"
    source = (
        (
            "from .dependency import greet\n"
            if indirect
            else "from . import dependency\ndef greet(): return dependency.greet()\n"
        )
        + "from pathlib import Path\n"
        + f"if not Path({str(marker)!r}).exists(): raise RuntimeError('controlled import failure')\n"
    )
    (tmp_path / "implementation.py").write_text(source, encoding="utf-8")
    (tmp_path / "dependency.py").write_text(
        "def greet(): return 'ready'\n", encoding="utf-8"
    )
    package = PluginModulePackage(
        name="retry-fixture",
        content_digest=hashlib.sha256((str(tmp_path) + source).encode()).hexdigest(),
        root=tmp_path,
    )
    with pytest.raises(RuntimeError, match="controlled import failure"):
        PLUGIN_MODULE_LOADER.resolve(package, "implementation:greet")
    namespace = f"_perdura_plugin_{package.content_digest}"
    assert f"{namespace}.implementation" not in sys.modules
    marker.touch()
    greet = PLUGIN_MODULE_LOADER.resolve(package, "implementation:greet")
    assert isinstance(greet, _RetryCallable)
    assert greet() == "ready"
