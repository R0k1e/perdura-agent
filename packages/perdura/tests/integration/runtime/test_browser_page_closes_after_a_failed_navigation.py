"""A page, and its session, close promptly after a failed navigation.

Scenarios: PCF-001, PCF-002, PCF-003, PCF-005.

Chromium drops a close sent while a page that already shows an error document
commits and loads another one. The renderer is CPU-throttled so that window is
wide on every run instead of on a lucky one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.browser_runtime import (
    BrowserPageResource,
    BrowserRuntime,
    create_browser_driver,
)
from helpers.reset_origin import ResetThenServeOrigin, authority_for
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_permission_enforcement import registration_of
from perdura.abi.execution.context import StepKernelCtx
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

# Far above a prompt close (milliseconds, measured) and far below both the Step
# deadline and the session close bound, so a pass cannot come from either.
_RENDERER_THROTTLE_RATE = 20
_NAVIGATE_AWAY = "url => new Promise(() => { window.location.href = url; })"


@dataclass(frozen=True)
class _Session:
    driver: BrowserRuntime
    context: StepKernelCtx
    browser_id: str
    page_id: str
    live: Page

    @property
    def page(self) -> dict[str, object]:
        return {"browser_id": self.browser_id, "page_id": self.page_id}


@asynccontextmanager
async def _throttled_session(origin: ResetThenServeOrigin) -> AsyncIterator[_Session]:
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = "context-browser-failed-navigation-close"
    context.run_id = "run-browser-failed-navigation-close"
    context.deadline = actor_test_deadline()
    context.network_egress = authority_for(origin)
    driver = create_browser_driver()
    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    opened = await driver.browser_new_page({"browser_id": browser_id}, context)
    page_id = str(opened["value"])
    resource = await driver.open({"connect_id": browser_id}, context)
    if not isinstance(resource, BrowserPageResource):
        raise TypeError(f"expected a BrowserResource, got {type(resource).__name__}")
    live = resource.page(page_id)
    throttle = await live.context.new_cdp_session(live)
    await throttle.send(
        "Emulation.setCPUThrottlingRate", {"rate": _RENDERER_THROTTLE_RATE}
    )
    try:
        yield _Session(driver, context, browser_id, page_id, live)
    except BaseException:
        if driver.holds({"browser_id": browser_id}, context_id=context.context_id):
            await asyncio.wait_for(
                driver.browser_close({"browser_id": browser_id}, context),
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
        raise


async def _returns_promptly(call: Awaitable[object], what: str) -> None:
    try:
        await asyncio.wait_for(call, RUNTIME_OBSERVATION_BUDGET_SECONDS)
    except TimeoutError as error:
        raise AssertionError(f"{what} stayed blocked during cleanup") from error


async def _failed_goto(session: _Session, url: str) -> str:
    with pytest.raises(PlaywrightError) as failure:
        await registration_of(session.driver.ops(), "browser.page.goto").provider(
            {**session.page, "arguments": {"url": url}}, session.context
        )
    return failure.value.message


async def _script_navigation(session: _Session, url: str) -> None:
    with pytest.raises(PlaywrightError):
        await registration_of(session.driver.ops(), "browser.page.evaluate").provider(
            {
                **session.page,
                "arguments": {"expression": _NAVIGATE_AWAY, "arg": url},
            },
            session.context,
        )


@pytest.mark.asyncio
async def test_an_agent_page_close_returns_after_a_failed_goto() -> None:
    with ResetThenServeOrigin(resets_before_success=10**6) as origin:
        async with _throttled_session(origin) as session:
            message = await _failed_goto(session, origin.url)
            await _returns_promptly(
                registration_of(session.driver.ops(), "browser.page.close").provider(
                    {**session.page, "arguments": {}}, session.context
                ),
                "browser.page.close",
            )
            await _returns_promptly(
                session.driver.browser_close(
                    {"browser_id": session.browser_id}, session.context
                ),
                "browser_close",
            )

    assert "net::ERR_" in message


@pytest.mark.asyncio
async def test_a_session_close_returns_after_a_failed_goto() -> None:
    with ResetThenServeOrigin(resets_before_success=10**6) as origin:
        async with _throttled_session(origin) as session:
            message = await _failed_goto(session, origin.url)
            await _returns_promptly(
                session.driver.browser_close(
                    {"browser_id": session.browser_id}, session.context
                ),
                "browser_close",
            )

    assert "net::ERR_" in message
    assert origin.connection_count == 2


@pytest.mark.asyncio
async def test_a_session_close_returns_while_a_script_navigation_fails() -> None:
    with ResetThenServeOrigin(resets_before_success=10**6) as origin:
        async with _throttled_session(origin) as session:
            # The first failure leaves the page on a loaded error document; the
            # second, started by the page's own script rather than a navigation
            # call, commits another one while the session closes.
            async with session.live.expect_event("load"):
                await _script_navigation(session, origin.url)
            await _script_navigation(session, origin.url)
            await _returns_promptly(
                session.driver.browser_close(
                    {"browser_id": session.browser_id}, session.context
                ),
                "browser_close",
            )

    assert origin.connection_count == 2


pytestmark = [pytest.mark.contract_family("runtime.browser")]
