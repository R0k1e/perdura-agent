"""Playwright and the Feishu SDK are installed on demand, so Perdura loads without them."""

from __future__ import annotations

import subprocess
import sys

from helpers.subprocess_environment import subprocess_environment

_BLOCK = (
    "import sys; sys.modules['playwright'] = None; sys.modules['lark_oapi'] = None; "
)

_CONCURRENT_FIRST_USE = """
import asyncio, sys, threading
from pathlib import Path

def refuse(event, _arguments):
    if event == "socket.connect":
        raise RuntimeError("an import opened a connection")
sys.addaudithook(refuse)

from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.plugins.builtin.feishu import app_registration, provider

declaration = provider.build_provider_declaration()
assert declaration.platform == "feishu"
assert app_registration is not None
assert "lark_oapi" not in sys.modules

implementations = PluginImplementations(
    module_loader=PLUGIN_MODULE_LOADER.load_module,
    package=PluginModulePackage(
        name=provider.FEISHU_LIVE_ADAPTER.plugin,
        content_digest="0" * 64,
        root=Path(provider.__file__).parent,
    ),
)
assert "lark_oapi" not in sys.modules
start = threading.Barrier(2)

def first_use():
    start.wait()
    return implementations.resolve(provider.FEISHU_LIVE_ADAPTER)

async def main():
    assert "lark_oapi" not in sys.modules
    worker = asyncio.create_task(asyncio.to_thread(first_use))
    await asyncio.sleep(0)
    on_the_loop = first_use()
    assert await worker is on_the_loop
    assert "lark_oapi" in sys.modules

asyncio.run(main())
"""


def _run(code: str, *, block: str = _BLOCK) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", block + code],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
        env=subprocess_environment(),
    )


def test_the_browser_and_feishu_registrations_import_without_their_sdks() -> None:
    completed = _run(
        "import perdura.plugins.builtin.browser.browser, "
        "perdura.plugins.builtin.browser.browser_navigation, "
        "perdura.plugins.builtin.browser.locator_replay, "
        "perdura.plugins.builtin.browser.plugin_ui_route, "
        "perdura.infra.setup.playwright_runtime_probe, "
        "perdura.plugins.builtin.feishu.provider, "
        "perdura.plugins.builtin.feishu.app_registration; "
        "import perdura.plugins.builtin.feishu.provider as fp; "
        "fp.build_provider_declaration()"
    )
    assert completed.returncode == 0, completed.stderr


def test_the_probe_reports_a_missing_package_with_its_install_command() -> None:
    completed = _run(
        "from perdura.infra.setup.playwright_runtime_probe import "
        "SubprocessPlaywrightRuntimeProbe as P; r = P().probe(); "
        "print(r.status.value, r.package_version, r.reason)"
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("failed not-installed")
    assert "perdura plugin-deps install tool-browser" in completed.stdout


def test_using_the_feishu_sdk_without_it_names_the_install_command() -> None:
    completed = _run("import perdura.plugins.builtin.feishu.live_adapter")
    assert completed.returncode != 0
    assert "perdura plugin-deps install feishu" in completed.stderr


def test_two_first_uses_at_once_import_the_feishu_adapter_once() -> None:
    """A setup check loads it on a worker thread while the Host builds a connection."""

    completed = _run(_CONCURRENT_FIRST_USE, block="")
    assert completed.returncode == 0, completed.stderr
