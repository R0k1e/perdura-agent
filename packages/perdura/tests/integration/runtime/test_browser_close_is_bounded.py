"""A browser close that Playwright never answers still returns within its bound.

Scenarios: BCB-001 and BCB-002 of a-browser-close-is-bounded.

The session is a real Playwright launch. Suspending its Playwright driver
process is what "the transport never answers close" is: every request the
close sends reaches a driver that never replies.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import anyio
import psutil
import pytest
from anyio.abc import Process
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_implementations
from helpers.network_object_admission import endpoint_authority
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from loguru import logger
from perdura.abi.execution.context import StepKernelCtx
from perdura.plugins.builtin.browser import driver as browser_driver
from perdura.plugins.builtin.browser.driver import BrowserDriver, BrowserResource
from perdura.plugins.builtin.browser.launched_processes import LaunchedProcesses

if TYPE_CHECKING:
    from loguru import Message

# The close bound these sessions run under. A suspended driver answers nothing,
# so the bound expires at any figure; the product's own figure only adds waiting.
_CLOSE_BOUND_MS = 2_000


@dataclass(frozen=True)
class _LaunchedProcesses:
    """The Playwright driver one session launched and the browser it started."""

    driver: psutil.Process
    browser: tuple[psutil.Process, ...]

    @property
    def every(self) -> tuple[psutil.Process, ...]:
        return (self.driver, *self.browser)


@dataclass(frozen=True)
class _UnansweredSession:
    browser_id: str
    resource: BrowserResource
    processes: _LaunchedProcesses


def _still_running(processes: _LaunchedProcesses) -> tuple[psutil.Process, ...]:
    _gone, alive = psutil.wait_procs(
        processes.every, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    return tuple(
        process
        for process in alive
        if process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    )


@contextmanager
def _reaped_on_exit(processes: _LaunchedProcesses) -> Iterator[None]:
    """Kill whatever a failed close left behind, so a failure leaks nothing."""

    try:
        yield
    finally:
        for process in processes.every:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                continue


@contextmanager
def _unanswered_steps() -> Iterator[list[object]]:
    """The step each expired-close diagnostic names, in the order recorded."""

    named: list[object] = []

    def record(message: Message) -> None:
        extra = message.record["extra"]
        if "unanswered" in extra:
            named.append(extra["unanswered"])

    sink_id = logger.add(record, level="WARNING")
    try:
        yield named
    finally:
        logger.remove(sink_id)


@pytest.fixture(autouse=True)
async def _another_child_is_alive_during_browser_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    original = BrowserDriver.browser_create
    children: list[Process] = []
    opened: list[BrowserResource] = []

    async def create(
        driver: BrowserDriver, params: dict[str, object], context: StepKernelCtx
    ) -> dict[str, object]:
        child = await anyio.open_process(
            [
                "uv",
                "run",
                "--no-sync",
                "python",
                "-c",
                "import sys; sys.stdin.buffer.read()",
            ],
            env=subprocess_environment(),
        )
        children.append(child)
        result = await original(driver, params, context)
        resource = await driver.open({"connect_id": str(result["browser_id"])}, context)
        if not isinstance(resource, BrowserResource):
            raise TypeError("browser fixture did not open a BrowserResource")
        opened.append(resource)
        return result

    monkeypatch.setattr(BrowserDriver, "browser_create", create)
    try:
        yield
        assert all(child.returncode is None for child in children)
    finally:
        for resource in opened:
            await resource.close()
        for child in children:
            if child.stdin is not None:
                await child.stdin.aclose()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await child.wait()
            await child.aclose()


def _context(name: str) -> StepKernelCtx:
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = f"context-{name}"
    context.run_id = f"run-{name}"
    context.deadline = actor_test_deadline()
    # No endpoint rules: external destinations stay unresolved. The close
    # fixture does not substitute an admission that allows every target.
    context.network_egress = endpoint_authority(rules=())
    return context


async def _open_unanswered_session(
    driver: BrowserDriver, context: StepKernelCtx, monkeypatch: pytest.MonkeyPatch
) -> _UnansweredSession:
    captured: list[_LaunchedProcesses] = []
    initialize = LaunchedProcesses.__init__

    def capture(processes, *, driver, browser):
        initialize(processes, driver=driver, browser=browser)
        captured.append(_LaunchedProcesses(driver=driver, browser=(browser,)))

    with monkeypatch.context() as launch:
        launch.setattr(LaunchedProcesses, "__init__", capture)
        created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    await driver.browser_new_page({"browser_id": browser_id}, context)
    resource = await driver.open({"connect_id": browser_id}, context)
    if not isinstance(resource, BrowserResource):
        raise TypeError(
            "test_browser_close_is_bounded.py:_open_unanswered_session: expected "
            f"BrowserResource; got {type(resource).__name__}"
        )
    (launched,) = captured
    browser = launched.browser[0]
    processes = _LaunchedProcesses(
        driver=launched.driver, browser=(browser, *browser.children(recursive=True))
    )
    processes.driver.suspend()
    monkeypatch.setattr(browser_driver, "CLOSE_BOUND_MS", _CLOSE_BOUND_MS)
    return _UnansweredSession(
        browser_id=browser_id, resource=resource, processes=processes
    )


@pytest.mark.asyncio
async def test_a_close_playwright_never_answers_returns_and_ends_its_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context("browser-close-unanswered")
    driver = BrowserDriver(implementations=builtin_implementations("tool-browser"))
    session = await _open_unanswered_session(driver, context, monkeypatch)

    with _reaped_on_exit(session.processes), _unanswered_steps() as unanswered:
        with pytest.raises(RuntimeError, match="live session access denied"):
            await driver.open(
                {"connect_id": session.browser_id}, _context("another-run")
            )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            closed = await driver.browser_close(
                {"browser_id": session.browser_id}, context
            )

        assert closed == {"ok": True, "closed": True, "browser_id": session.browser_id}
        assert _still_running(session.processes) == ()
        assert unanswered == ["context.close"]


@pytest.mark.asyncio
async def test_an_expired_close_still_releases_the_session_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context("browser-close-expired-releases")
    driver = BrowserDriver(implementations=builtin_implementations("tool-browser"))
    session = await _open_unanswered_session(driver, context, monkeypatch)

    with _reaped_on_exit(session.processes), _unanswered_steps() as unanswered:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await driver.close(session.resource, context)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await driver.close(session.resource, context)

        with pytest.raises(RuntimeError, match="no longer held"):
            await driver.open({"connect_id": session.browser_id}, context)
        assert _still_running(session.processes) == ()
        assert unanswered == ["context.close"]


pytestmark = [pytest.mark.contract_family("runtime.browser")]
