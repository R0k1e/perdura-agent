"""What a browser wait commits when its bound elapses."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_implementations, builtin_plugin_module
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationOutcome, SyscallErrorCategory
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.browser.driver import BrowserDriver, BrowserResource
from perdura.plugins.builtin.browser.locator_surface_generated import LOCATOR_MEMBERS

_BOUND_SECONDS = 7.5


# Playwright's own timeout, which the driver recognises by its class name.
_PlaywrightTimeout = type("TimeoutError", (Exception,), {})


class _Recording(UnexpectedRunOwnedOperations):
    def __init__(self) -> None:
        self.completions: list[HandleCompletion] = []
        self.finished = asyncio.Event()

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)
        self.finished.set()

    async def submit_handle_operation(self, submission):
        self.submission = submission


@pytest.mark.asyncio
async def test_a_timed_out_browser_wait_states_the_bound_that_applied(
    monkeypatch,
) -> None:
    operations = _Recording()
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
        context_id="context",
        run_id="run",
        deadline=actor_test_deadline(),
        network_egress=host_configured_egress,
        run_owned_operations=operations,
    )
    await driver.open_context(context.context_id)
    created = await driver.browser_new_page({"browser_id": "browser"}, context)
    member = next(item for item in LOCATOR_MEMBERS if item.name == "wait_for")
    operation = next(item for item in driver.ops() if item.name == member.operation)
    try:
        await operation.provider(
            {
                "browser_id": "browser",
                "page_id": created["value"],
                "arguments": {"timeout": _BOUND_SECONDS * 1000},
            },
            context,
        )
        await asyncio.wait_for(
            operations.finished.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
    finally:
        await driver.shutdown()

    (completion,) = operations.completions
    assert isinstance(completion, HandleCompletionWithError)
    assert completion.status is OperationOutcome.TIMED_OUT
    assert completion.error.category is SyscallErrorCategory.TIMEOUT
    assert completion.error.details == {"timeout_seconds": _BOUND_SECONDS}


pytestmark = pytest.mark.contract_family("plugin.browser")
