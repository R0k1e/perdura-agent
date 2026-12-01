"""A Host close records closed; a disconnect without that record is crashed."""

from __future__ import annotations

from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.syscall import SyscallErrorCategory
from perdura.abi.plugin.browser import BrowserSessionEnded
from perdura.abi.plugin.resource_driver import HeldResource
from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    normalize_vfs_error,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.browser.browser import BrowserSession
from perdura.plugins.builtin.browser.driver import BrowserDriver, BrowserNetworkProxy
from perdura.plugins.builtin.browser.launched_processes import LaunchedProcesses
from perdura.primitive.identities import ContextId, RunId
from playwright.async_api import Browser, BrowserContext, Playwright

pytestmark = [pytest.mark.contract_family("runtime.execution")]

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_BROWSER_ID = "browser1"
_PAGE_ID = "page-1"
_SESSION = {"browser_id": _BROWSER_ID}
_PAGE = {"browser_id": _BROWSER_ID, "page_id": _PAGE_ID}


async def held_browser(monkeypatch):
    browser = MagicMock(spec=Browser)
    browser_context = MagicMock(spec=BrowserContext)
    page = MagicMock()
    page.url = "about:blank"
    page.viewport_size = None
    page.is_closed.return_value = False
    browser_context.pages = [page]
    browser_context.new_page = AsyncMock(return_value=page)
    monkeypatch.setattr(BrowserNetworkProxy, "open", AsyncMock())
    monkeypatch.setattr(
        BrowserNetworkProxy, "url", PropertyMock(return_value="http://127.0.0.1:12345")
    )
    browser.new_context = AsyncMock(return_value=browser_context)
    playwright = MagicMock(spec=Playwright)
    playwright.chromium.launch = AsyncMock(return_value=browser)
    module = ModuleType("recorded_playwright_launch")
    module.start_playwright = AsyncMock(return_value=playwright)
    implementations = builtin_implementations(
        "tool-browser", module_loader=lambda _package, _module: module
    )
    driver = BrowserDriver(implementations=implementations)
    monkeypatch.setattr(LaunchedProcesses, "of", AsyncMock(return_value=MagicMock()))
    with patch(
        "perdura.plugins.builtin.browser.driver.uuid.uuid4",
        return_value=SimpleNamespace(hex=_BROWSER_ID),
    ):
        await driver.open({}, _context())
    with patch(
        "perdura.plugins.builtin.browser.driver.uuid.uuid4",
        return_value=SimpleNamespace(hex=_PAGE_ID),
    ):
        await driver.browser_new_page({"browser_id": _BROWSER_ID}, _context())
    assert driver.holds(_SESSION, context_id=_CONTEXT_ID)
    assert driver.holds(_PAGE, context_id=_CONTEXT_ID)
    return driver, browser


def _context():
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = _CONTEXT_ID
    context.run_id = _RUN_ID
    context.network_egress = host_configured_egress
    return context


@pytest.mark.asyncio
async def test_browser_close_records_closed_for_the_session_and_its_pages(
    monkeypatch,
) -> None:
    driver, browser = await held_browser(monkeypatch)

    closed = await driver.browser_close({"browser_id": _BROWSER_ID}, _context())

    assert closed == {"ok": True, "closed": True, "browser_id": _BROWSER_ID}
    assert driver.holds(_SESSION, context_id=_CONTEXT_ID) is False
    assert driver.holds(_PAGE, context_id=_CONTEXT_ID) is False
    assert driver.recorded_end(_SESSION, context_id=_CONTEXT_ID) is SessionState.CLOSED
    assert driver.recorded_end(_PAGE, context_id=_CONTEXT_ID) is SessionState.CLOSED


@pytest.mark.asyncio
async def test_release_held_records_closed(monkeypatch) -> None:
    driver, browser = await held_browser(monkeypatch)

    await driver.release_held(
        HeldResource(
            handle_type=BrowserSession.contract.handle_type,
            identity=(("browser_id", _BROWSER_ID),),
        ),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
    )

    assert driver.holds(_SESSION, context_id=_CONTEXT_ID) is False
    assert driver.recorded_end(_SESSION, context_id=_CONTEXT_ID) is SessionState.CLOSED


@pytest.mark.asyncio
async def test_a_disconnect_without_a_close_record_is_crashed(monkeypatch) -> None:
    driver, browser = await held_browser(monkeypatch)
    event, handler = browser.on.call_args.args
    assert event == "disconnected"

    handler()

    assert driver.holds(_SESSION, context_id=_CONTEXT_ID) is False
    assert driver.holds(_PAGE, context_id=_CONTEXT_ID) is False
    assert driver.recorded_end(_SESSION, context_id=_CONTEXT_ID) is SessionState.CRASHED
    assert driver.recorded_end(_PAGE, context_id=_CONTEXT_ID) is SessionState.CRASHED


@pytest.mark.asyncio
async def test_a_close_record_wins_over_a_later_disconnect(monkeypatch) -> None:
    driver, browser = await held_browser(monkeypatch)

    await driver.browser_close({"browser_id": _BROWSER_ID}, _context())
    event, handler = browser.on.call_args.args
    assert event == "disconnected"
    handler()

    assert driver.recorded_end(_SESSION, context_id=_CONTEXT_ID) is SessionState.CLOSED
    assert driver.holds(_SESSION, context_id=_CONTEXT_ID) is False


async def _prepare(driver, operation: str, arguments, ctx):
    registered = next(op for op in driver.ops() if op.name == operation)
    assert registered.prepare is not None
    return await registered.prepare(arguments, ctx)


def _normalized(error: Exception):
    return normalize_vfs_error(error, "BrowserDriver", operation_id=OperationId("op-1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["browser.close", "browser.page.title"])
async def test_a_call_on_a_crashed_session_is_a_typed_crash_not_an_ownership_refusal(
    monkeypatch, operation: str
) -> None:
    driver, browser = await held_browser(monkeypatch)
    _event, handler = browser.on.call_args.args
    handler()
    arguments = _SESSION if operation == "browser.close" else _PAGE

    with pytest.raises(BrowserSessionEnded) as raised:
        await _prepare(driver, operation, dict(arguments), _context())

    assert not isinstance(raised.value, ValueError)
    assert raised.value.reason is SessionState.CRASHED
    error = _normalized(raised.value)
    assert error.code == "browser_session_crashed"
    assert error.category is SyscallErrorCategory.EXTERNAL
    assert error.expected is True


@pytest.mark.asyncio
async def test_a_call_on_a_closed_session_has_its_own_typed_code(monkeypatch) -> None:
    driver, _browser = await held_browser(monkeypatch)
    await driver.browser_close({"browser_id": _BROWSER_ID}, _context())

    with pytest.raises(BrowserSessionEnded) as raised:
        await _prepare(driver, "browser.close", dict(_SESSION), _context())

    assert isinstance(raised.value, ResourceClosed)
    assert _normalized(raised.value).code == "browser_session_closed"


@pytest.mark.asyncio
async def test_another_context_keeps_the_ownership_refusal_for_an_ended_session(
    monkeypatch,
) -> None:
    driver, browser = await held_browser(monkeypatch)
    _event, handler = browser.on.call_args.args
    handler()
    other = _context()
    other.context_id = ContextId("context-2")

    with pytest.raises(ValueError) as raised:
        await _prepare(driver, "browser.close", dict(_SESSION), other)

    assert not isinstance(raised.value, BrowserSessionEnded)
    with pytest.raises(ValueError):
        await _prepare(driver, "browser.close", {"browser_id": "never"}, _context())


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["browser.close", "browser.page.title"])
async def test_a_context_that_does_not_hold_a_live_session_is_refused(
    monkeypatch, operation: str
) -> None:
    driver, _browser = await held_browser(monkeypatch)
    other = _context()
    other.context_id = ContextId("context-2")
    arguments = _SESSION if operation == "browser.close" else _PAGE

    with pytest.raises(ValueError) as raised:
        await _prepare(driver, operation, dict(arguments), other)

    assert not isinstance(raised.value, BrowserSessionEnded)
    assert driver.holds(_SESSION, context_id=_CONTEXT_ID)
    assert driver.holds(_PAGE, context_id=_CONTEXT_ID)
    assert not driver.holds(_SESSION, context_id=ContextId("context-2"))


@pytest.mark.asyncio
async def test_a_held_session_serves_a_later_execution_of_its_context(
    monkeypatch,
) -> None:
    driver, _browser = await held_browser(monkeypatch)
    later = _context()
    later.run_id = RunId("run-2")
    later.instance_id = "instance-1"

    prepared = await _prepare(driver, "browser.page.title", dict(_PAGE), later)

    assert prepared is not None
    assert driver.holds(_SESSION, context_id=_CONTEXT_ID)
    assert driver.held_by(context_id=_CONTEXT_ID, run_id=RunId("run-2")) == (
        HeldResource(
            handle_type=BrowserSession.contract.handle_type,
            identity=(("browser_id", _BROWSER_ID),),
        ),
    )


@pytest.mark.asyncio
async def test_a_closed_page_refuses_a_page_call(monkeypatch) -> None:
    driver, browser = await held_browser(monkeypatch)
    page = browser.new_context.return_value.new_page.return_value
    page.is_closed.return_value = True

    with pytest.raises(ValueError):
        await _prepare(driver, "browser.page.title", dict(_PAGE), _context())

    assert not driver.holds(_PAGE, context_id=_CONTEXT_ID)
    assert driver.holds(_SESSION, context_id=_CONTEXT_ID)
