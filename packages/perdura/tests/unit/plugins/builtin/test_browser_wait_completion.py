"""What a browser wait commits when its bound elapses."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_implementations, builtin_plugin_module
from helpers.handle_work import HandleWorkHost
from perdura.abi.execution.syscall import OperationOutcome, SyscallErrorCategory
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.browser.driver import BrowserDriver, BrowserResource
from perdura.plugins.builtin.browser.locator_surface import LOCATOR_MEMBERS

_BOUND_SECONDS = 7.5


# Playwright's own timeout, which the driver recognises by its class name.
_PlaywrightTimeout = type("TimeoutError", (Exception,), {})


@pytest.mark.asyncio
async def test_a_timed_out_browser_wait_states_the_bound_that_applied(
    monkeypatch,
) -> None:
    operations = HandleWorkHost()
    page = MagicMock()
    page.url = "about:blank"
    page.viewport_size = None
    page.is_closed.return_value = False
    native_context = MagicMock()
    native_context.pages = [page]
    native_context.new_page = AsyncMock(return_value=page)
    resource = BrowserResource(
        MagicMock(),
        MagicMock(),
        native_context,
        MagicMock(),
        MagicMock(),
        "browser",
        "context",
        "run",
    )
    driver = BrowserDriver(implementations=builtin_implementations("tool-browser"))
    monkeypatch.setattr(driver, "open", AsyncMock(return_value=resource))
    replay = builtin_plugin_module("tool-browser", "locator_replay")

    async def timeout(*args, **kwargs):
        raise _PlaywrightTimeout("Timeout 7500ms exceeded.")

    monkeypatch.setattr(
        replay, "condition_held_at_start", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(replay, "wait_member", timeout)
    context = SimpleNamespace(
        instance_id="instance",
        context_id="context",
        run_id="run",
        deadline=actor_test_deadline(),
        network_egress=host_configured_egress,
        run_owned_operations=operations,
    )
    created = await driver.browser_new_page({"browser_id": "browser"}, context)
    member = next(item for item in LOCATOR_MEMBERS if item.name == "wait_for")
    operation = next(item for item in driver.ops() if item.name == member.operation)
    try:
        handle = await operations.call(
            operation.prepare,
            operation.name,
            {
                "browser_id": "browser",
                "page_id": created["value"],
                "arguments": {"timeout": _BOUND_SECONDS * 1000},
            },
            context,
        )
        ended = await operations.ended(handle["operation_id"])
    finally:
        await driver.shutdown()

    assert ended.outcome is OperationOutcome.TIMED_OUT
    assert ended.error is not None
    assert ended.error.category is SyscallErrorCategory.TIMEOUT
    assert ended.error.details == {"timeout_seconds": _BOUND_SECONDS}


pytestmark = pytest.mark.contract_family("plugin.browser")
