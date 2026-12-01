"""A Browser action reports its own failure, not a background request's refusal.

Real Chromium goes through the production BrowserDriver and its Browser network
proxy. One local origin serves a page that keeps polling a second origin the
network permission refuses, so refused requests happen between Steps and while
an action runs. An action is attributed only a refusal of its own request.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol, runtime_checkable
from unittest.mock import MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.browser_execution import BrowserAuthority
from helpers.builtin_plugins import builtin_implementations
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_permission_enforcement import registration_of
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.json import JsonObject
from perdura.abi.plugin.browser import BrowserConfig
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.implementation import (
    PluginImplementationReference,
    PluginImplementationResolver,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.plugins.builtin.browser.browser import BrowserSession, PageHandle
from perdura.primitive.identities import ContextId, InstanceId
from playwright.async_api import Error as PlaywrightError
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)

_PAGE = """<!doctype html><title>Poller</title>
<button class="dup">one</button><button class="dup">two</button>
<button id="off" disabled>off</button>
<button id="ok" onclick="window.ok = 1">ok</button>
<script>
window.failed = 0;
setInterval(
  () => fetch("http://127.0.0.1:{blocked}/poll").catch(() => window.failed++), 50);
</script>"""


@runtime_checkable
class _BrowserDriverModule(Protocol):
    def BrowserDriver(
        self,
        config: BrowserConfig | None = None,
        *,
        implementations: PluginImplementationResolver,
    ) -> PluginKernelOpRegistrar: ...


@contextmanager
def _origin(body: str) -> Iterator[int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


class _NoNetworkAuthority(BrowserAuthority):
    """Reaches the page origin only; every other endpoint is refused unasked."""

    served_port = 0

    async def lineage(self, context_id):
        base = await super().lineage(context_id)
        return base.model_copy(
            update={"network": False, "approval": ApprovalPolicy.NEVER}
        )

    async def require_permissions(self, requirements, **options):
        if all(item.object.port == self.served_port for item in requirements):
            return
        await super().require_permissions(requirements, **options)


@asynccontextmanager
async def _polling_page() -> AsyncIterator[tuple[PageHandle, int]]:
    with (
        _origin("") as blocked,
        _origin(_PAGE.replace("{blocked}", str(blocked))) as served,
    ):
        implementations = builtin_implementations("tool-browser")
        driver = implementations.resolve(
            PluginImplementationReference(
                plugin=plugin_name("tool-browser"),
                module="driver",
                interface=_BrowserDriverModule,
            )
        ).BrowserDriver(None, implementations=implementations)
        kernel = MagicMock(spec=StepKernelCtx)
        kernel.context_id = "job-browser-attribution"
        kernel.run_id = "task-browser-attribution"
        kernel.deadline = actor_test_deadline()
        kernel.instance_id = InstanceId("browser-attribution")
        authority = _NoNetworkAuthority(
            owner=ContextId(kernel.context_id), instance_id=kernel.instance_id
        )
        authority.served_port = served
        kernel.require_permissions = authority.require_permissions
        kernel.network_egress = TaskEgressAuthority(
            admission=authority,
            instance_id=kernel.instance_id,
        )
        created = _JSON_OBJECT.validate_python(
            await registration_of(driver.ops(), "browser.create").provider({}, kernel)
        )
        browser_id = str(created["browser_id"])

        async def sys_call(operation: str, payload: dict[str, object]) -> object:
            return await registration_of(driver.ops(), operation).provider(
                payload, kernel
            )

        sandbox = MagicMock()
        sandbox.sys_call = sys_call
        set_sandbox_ctx(sandbox)
        set_tool_invoker(direct_tool_invoker())
        try:
            page = await BrowserSession(browser_id=browser_id).new_page()
            await page.goto(f"http://127.0.0.1:{served}/")
            # The page has already sent refused requests between Steps.
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while await page.evaluate("window.failed") < 3:
                    await asyncio.sleep(0.05)
            yield page, blocked
        finally:
            set_tool_invoker(None)
            set_sandbox_ctx(None)
            await driver.browser_close({"browser_id": browser_id}, kernel)


@pytest.mark.asyncio
async def test_a_click_matching_several_elements_fails_as_playwright_says():
    async with _polling_page() as (page, _blocked):
        with pytest.raises(PlaywrightError) as failure:
            await page.locator("button.dup").click()
    assert not isinstance(failure.value, NetworkEgressDenied)


@pytest.mark.asyncio
async def test_a_click_that_times_out_fails_as_its_own_timeout_and_names_the_refusal():
    async with _polling_page() as (page, _blocked):
        with pytest.raises(Exception) as failure:
            await page.locator("#off").click()
    assert not isinstance(failure.value, NetworkEgressDenied)
    # A request refused while the action ran is named beside its failure.
    assert failure.value.__notes__


@pytest.mark.asyncio
async def test_a_page_script_error_fails_as_playwright_says():
    async with _polling_page() as (page, _blocked):
        with pytest.raises(PlaywrightError) as failure:
            await page.evaluate("nothere()")
    assert not isinstance(failure.value, NetworkEgressDenied)


@pytest.mark.asyncio
async def test_a_navigation_the_proxy_refuses_is_the_actions_egress_refusal():
    async with _polling_page() as (page, blocked):
        with pytest.raises(NetworkEgressDenied):
            await page.goto(f"http://127.0.0.1:{blocked}/away")


@pytest.mark.asyncio
async def test_a_succeeding_action_stays_successful_and_leaves_no_stale_refusal():
    async with _polling_page() as (page, _blocked):
        await page.locator("#ok").click()
        assert await page.evaluate("window.ok") == 1
        with pytest.raises(PlaywrightError) as later:
            await page.locator("button.dup").click()
    assert not isinstance(later.value, NetworkEgressDenied)
