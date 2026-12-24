"""Playwright and the Feishu SDK are installed on demand, so Perdura loads without them."""

from __future__ import annotations

import subprocess
import sys

from helpers.subprocess_environment import subprocess_environment

_BLOCK = (
    "import sys; sys.modules['playwright'] = None; sys.modules['lark_oapi'] = None; "
)


def _run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", _BLOCK + code],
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
        "perdura.plugins.builtin.feishu.adapter"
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
    completed = _run(
        "from perdura.plugins.builtin.feishu.sdk_import import load_feishu_sdk; "
        "load_feishu_sdk()"
    )
    assert completed.returncode != 0
    assert "perdura plugin-deps install feishu" in completed.stderr
