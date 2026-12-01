"""Run the wall-clock budget check against the tests it is handed."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_CHECKER = (
    Path(__file__).resolve().parents[5]
    / ".github/ci/checks/check_test_wall_clock_budgets.py"
)
_JUDGED = "packages/perdura/tests/integration/test_budgeted.py"

_UNMARKED = """import subprocess

import anyio


async def test_waits() -> None:
    with anyio.fail_after(5):
        await anyio.sleep(0)
    subprocess.run(["true"], check=True, timeout=30)
"""

_MARKED = """import subprocess

import anyio
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


async def test_waits() -> None:
    # product-budget: the scope deadline is the behaviour under test
    with anyio.fail_after(5):
        await anyio.sleep(0)
    subprocess.run(["true"], check=True, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
"""


_UNIT = "apps/dashboard-web/src/domains/example/Waits.test.tsx"
_FLOW = "apps/dashboard-web/tests/integration/exampleFlow.mjs"

_UNMARKED_UNIT = """import { expect, it, vi } from "vitest";

it("waits", async () => {
  const shown = () => document.querySelector("[data-done]");
  await vi.waitFor(() => expect(shown()).not.toBeNull());
  await vi.waitFor(
    () => expect(shown()).not.toBeNull(),
    { timeout: 5_000 },
  );
});
"""

_MARKED_UNIT = """import { untilObserved } from "@/__tests__/observedUpdate";
import { expect, it, vi } from "vitest";

it("waits", async () => {
  const shown = () => document.querySelector("[data-done]");
  await vi.waitFor(() => expect(shown()).not.toBeNull(), untilObserved);
  await vi.waitFor(() => expect(shown()).not.toBeNull(), { ...untilObserved, interval: 5 });
  // product-budget: the one-second window is the behaviour under test
  await vi.waitFor(() => expect(shown()).toBeNull(), { timeout: 1_000 });
});
"""

_UNMARKED_FLOW = """import { chromium } from "playwright";

const browser = await chromium.launch();
const page = await browser.newPage();
const settle = 3_000;
await page.locator(".card").waitFor({ state: "visible", timeout: 15_000 });
await page.waitForFunction(() => document.title !== "", undefined, {
  timeout: settle,
});
await page.waitForTimeout(500);
"""

_MARKED_FLOW = """import { chromium } from "playwright";
import { FLOW_OBSERVATION_BACKSTOP_MS, underObservationBackstop } from "./observationBackstop.mjs";

const browser = await chromium.launch();
const page = underObservationBackstop(await browser.newPage());
await page.locator(".card").waitFor({ state: "visible", timeout: FLOW_OBSERVATION_BACKSTOP_MS });
// A string that only mentions timeout: 5_000 is not a wait.
const label = "timeout: 5_000";
// product-budget: the notice promises to close within two seconds
await page.locator(".notice").waitFor({ state: "hidden", timeout: 2_000 });
page.setDefaultNavigationTimeout(0);
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Run the repository's wall-clock budget check over a test file this test writes.",
)
def _check(
    root: Path, source: str, judged_path: str = _JUDGED
) -> subprocess.CompletedProcess[str]:
    judged = root / judged_path
    judged.parent.mkdir(parents=True)
    judged.write_text(source, encoding="utf-8")
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed checker and test-owned root
        [sys.executable, str(_CHECKER), "--root", str(root)],
        env=subprocess_environment(),
        capture_output=True,
        text=True,
        check=False,
    )


def test_an_unmarked_budget_is_refused_at_its_file_and_line(tmp_path: Path) -> None:
    result = _check(tmp_path, _UNMARKED)

    assert result.returncode == 1
    refused = {
        line.split()[0] for line in result.stderr.splitlines() if line.startswith("  ")
    }
    assert refused == {f"{_JUDGED}:7", f"{_JUDGED}:9"}


def test_a_marked_or_backstop_budget_is_accepted(tmp_path: Path) -> None:
    result = _check(tmp_path, _MARKED)

    assert result.returncode == 0, result.stderr


def _refused(result: subprocess.CompletedProcess[str]) -> set[str]:
    return {
        line.split()[0] for line in result.stderr.splitlines() if line.startswith("  ")
    }


def test_a_dashboard_wait_without_the_shared_backstop_is_refused_at_its_line(
    tmp_path: Path,
) -> None:
    result = _check(tmp_path, _UNMARKED_UNIT, _UNIT)

    assert result.returncode == 1
    assert _refused(result) == {f"{_UNIT}:5", f"{_UNIT}:6"}


def test_a_dashboard_wait_on_the_backstop_or_marked_is_accepted(
    tmp_path: Path,
) -> None:
    result = _check(tmp_path, _MARKED_UNIT, _UNIT)

    assert result.returncode == 0, result.stderr


def test_a_literal_browser_flow_timeout_is_refused_at_its_line(
    tmp_path: Path,
) -> None:
    result = _check(tmp_path, _UNMARKED_FLOW, _FLOW)

    assert result.returncode == 1
    assert _refused(result) == {f"{_FLOW}:6", f"{_FLOW}:8", f"{_FLOW}:10"}


def test_a_browser_flow_timeout_on_the_backstop_or_marked_is_accepted(
    tmp_path: Path,
) -> None:
    result = _check(tmp_path, _MARKED_FLOW, _FLOW)

    assert result.returncode == 0, result.stderr
