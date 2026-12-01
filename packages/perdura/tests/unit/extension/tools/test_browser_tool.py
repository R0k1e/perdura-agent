"""Behavior tests for the browser tool and task-owned live resource."""

from __future__ import annotations

import base64
import inspect
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol, runtime_checkable
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_implementations
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.network_object_admission import endpoint_authority, endpoint_rule
from helpers.served_http_app import serve_http_app
from helpers.tool_permission_enforcement import registration_of
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.json import JsonObject
from perdura.abi.plugin.browser import BrowserBackend
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.implementation import (
    PluginImplementationReference,
    PluginImplementationResolver,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.permission import NetworkNamespace
from perdura.abi.tool.specification import ToolEffect
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.browser.browser import BrowserTool, PageHandle
from perdura.plugins.builtin.browser.browser_results import BROWSER_READ_CHAR_BUDGET
from perdura.plugins.builtin.browser.driver import BrowserDriver
from perdura.plugins.builtin.browser.locator_handle import LocatorHandle
from pydantic import TypeAdapter
from unit.plugins.builtin.test_browser_session_end_record import held_browser

_JSON_OBJECT = TypeAdapter(JsonObject)


@runtime_checkable
class _BrowserDriverModule(Protocol):
    def BrowserDriver(
        self, *, implementations: PluginImplementationResolver
    ) -> PluginKernelOpRegistrar: ...


@runtime_checkable
class _BrowserMember(Protocol):
    def __call__(self, *args: object, **kwargs: object) -> object: ...


def _call_member(handle: object, name: str, *args: object, **kwargs: object) -> object:
    member = getattr(handle, name)
    assert isinstance(member, _BrowserMember)
    return member(*args, **kwargs)


async def _invoke_member(
    handle: object, name: str, *args: object, **kwargs: object
) -> object:
    result = _call_member(handle, name, *args, **kwargs)
    assert inspect.isawaitable(result)
    return await result


def _locator(handle: PageHandle, selector: str) -> LocatorHandle:
    result = _call_member(handle, "locator", selector)
    assert isinstance(result, LocatorHandle)
    return result


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    """Supply the invocation seam these provider callables now require.

    Visible tool invocation goes through a runtime-owned invoker so concurrent
    calls keep their own attribution. These tests drive the provider callables
    directly, with no runtime to install one, so they supply the direct invoker
    instead of the bookkeeping one.
    """
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)


def test_browser_contract_exposes_one_create_provider() -> None:
    spec = BrowserTool().spec

    assert spec.execution is not None
    assert spec.execution.kernel_ops == frozenset({"browser.create"})
    assert spec.signature.startswith("await browser.create(")
    assert (
        BrowserDriver(
            implementations=builtin_implementations("tool-browser")
        ).config.backend
        is BrowserBackend.PLAYWRIGHT_CHROMIUM
    )


def test_browser_create_is_mutating() -> None:
    """Opening a session launches a live browser process/page: MUTATE."""
    assert BrowserTool().spec.effect is ToolEffect.MUTATE


def test_browser_handle_method_effect_classification() -> None:
    """Each PageHandle method declares the effect a check context relies on."""
    expected_effects = {
        "goto": ToolEffect.MUTATE,
        "evaluate": ToolEffect.MUTATE,
        "set_viewport_size": ToolEffect.MUTATE,
        "close": ToolEffect.MUTATE,
        "get_by_role": ToolEffect.OBSERVE,
        "aria_snapshot": ToolEffect.OBSERVE,
        "title": ToolEffect.OBSERVE,
        "is_closed": ToolEffect.OBSERVE,
        "console_messages": ToolEffect.OBSERVE,
        "requests": ToolEffect.OBSERVE,
        "screenshot": ToolEffect.OBSERVE,
    }
    actual_effects = {
        method.name: method.effect
        for method in PageHandle.contract.methods
        if method.name in expected_effects
    }

    assert actual_effects == expected_effects


@pytest.mark.asyncio
async def test_browser_handle_routes_identity_without_live_driver_state() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value={"value": "body text"})
    set_sandbox_ctx(ctx)
    handle = PageHandle(
        browser_id="browser-1",
        page_id="page-1",
    )

    result = await _invoke_member(_locator(handle, "#body"), "text_content")

    assert result == "body text"


@pytest.mark.asyncio
async def test_aria_snapshot_is_playwrights_text_and_a_ref_is_a_locator() -> None:
    snapshot_text = '- button "Go" [ref=e3]'
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(side_effect=({"value": snapshot_text}, {"value": None}))
    set_sandbox_ctx(ctx)
    handle = PageHandle(browser_id="browser-1", page_id="page-1")

    snap = await _invoke_member(handle, "aria_snapshot", mode="ai")
    assert snap == snapshot_text
    await _invoke_member(_locator(handle, "aria-ref=e3"), "click")
    click_call = ctx.sys_call.await_args_list[1]
    assert click_call.args[0] == "browser.locator.click"
    (step,) = click_call.args[1]["chain"]["steps"]
    assert step["kwargs"]["selector"] == "aria-ref=e3"


@pytest.mark.asyncio
async def test_aria_snapshot_without_mode_asks_for_the_ai_snapshot() -> None:
    """BROWSER-AI-DEFAULT-002: the declared default is what the Host receives."""
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value={"value": '- heading "Hi" [ref=e1]'})
    set_sandbox_ctx(ctx)
    handle = PageHandle(browser_id="browser-1", page_id="page-1")

    await _invoke_member(handle, "aria_snapshot")
    await _invoke_member(_locator(handle, "h1"), "aria_snapshot", depth=1)
    await _invoke_member(handle, "aria_snapshot", mode="default")

    sent = [
        (call.args[0], call.args[1]["arguments"])
        for call in ctx.sys_call.await_args_list
    ]
    assert sent == [
        ("browser.page.aria_snapshot", {"mode": "ai"}),
        ("browser.locator.aria_snapshot", {"depth": 1, "mode": "ai"}),
        ("browser.page.aria_snapshot", {"mode": "default"}),
    ]


@pytest.mark.asyncio
async def test_evaluate_sends_a_script_that_reads_the_dom_to_the_host() -> None:
    scripts = (
        "() => document.body.innerHTML",
        "() => document.documentElement.outerHTML",
        "() => document.body.innerText",
        "() => document.querySelectorAll('*').length",
    )
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(side_effect=[{"value": f"read {n}"} for n in range(4)])
    set_sandbox_ctx(ctx)
    handle = PageHandle(browser_id="browser-1", page_id="page-1")

    results = [await _invoke_member(handle, "evaluate", script) for script in scripts]

    assert results == [f"read {n}" for n in range(4)]


@pytest.mark.asyncio
async def test_evaluate_still_returns_legal_json() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value={"value": {"ok": True, "n": 2}})
    set_sandbox_ctx(ctx)
    handle = PageHandle(browser_id="browser-1", page_id="page-1")

    result = await _invoke_member(
        handle, "evaluate", "(x) => ({ok: true, n: x + 1})", 1
    )

    assert result == {"ok": True, "n": 2}


@pytest.mark.asyncio
async def test_browser_screenshot_uses_existing_file_media_presentation(
    tmp_path: Path,
) -> None:
    encoded_png = base64.b64encode(b"png").decode("ascii")
    ctx = MagicMock(private=str(tmp_path))
    ctx.sys_call = AsyncMock(side_effect=({"value": encoded_png}, {"kind": "image"}))
    set_sandbox_ctx(ctx)
    handle = PageHandle(
        browser_id="browser-1",
        page_id="page-1",
    )

    absolute_path = await _invoke_member(handle, "screenshot")

    assert Path(absolute_path).is_absolute()
    assert Path(absolute_path).read_bytes() == b"png"


@pytest.mark.asyncio
async def test_browser_live_resource_is_reachable_by_later_executions_of_its_context(
    monkeypatch,
) -> None:
    driver, browser = await held_browser(monkeypatch)
    owner = MagicMock(
        context_id="context-1", run_id="run-1", network_egress=host_configured_egress
    )
    try:
        resource = await driver.open({"connect_id": "browser1"}, owner)
        assert await driver.open({"connect_id": "browser1"}, owner) is resource
        successor = MagicMock(
            context_id="context-1",
            run_id="run-2",
            network_egress=host_configured_egress,
        )
        assert await driver.open({"connect_id": "browser1"}, successor) is resource
        stranger = MagicMock(
            context_id="context-2",
            run_id="run-3",
            network_egress=host_configured_egress,
        )
        with pytest.raises(RuntimeError):
            await driver.open({"connect_id": "browser1"}, stranger)
    finally:
        await driver.shutdown()


# -- EMPTY-DISTINGUISHABLE-005: a reply the read tools cannot read raises,
# -- rather than being coerced through str()/bool() into a value that looks
# -- like a real answer. (A Locator read answers with Playwright's own type, so
# -- None from text_content() is an answer, not an unreadable reply.)


@pytest.mark.asyncio
async def test_a_read_raises_on_a_reply_it_cannot_read() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value=None)
    set_sandbox_ctx(ctx)
    handle = PageHandle(browser_id="browser-1", page_id="page-1")

    with pytest.raises(ValueError, match=r"browser\.page\.title"):
        await _invoke_member(handle, "title")


@pytest.mark.asyncio
async def test_screenshot_raises_on_a_reply_it_cannot_read() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value={"value": None})
    set_sandbox_ctx(ctx)
    handle = PageHandle(browser_id="browser-1", page_id="page-1")

    with pytest.raises(ValueError, match=r"browser\.page\.screenshot"):
        await _invoke_member(handle, "screenshot")


_BOUNDS_BLOB = "probe-blob-" + ("x" * BROWSER_READ_CHAR_BUDGET)
_BOUNDS_HTML = (
    "<!doctype html><html><body>"
    f"<p id='blob'>{_BOUNDS_BLOB}</p>"
    "<script>console.log('probe-console');</script>"
    "</body></html>"
).encode()


@pytest.mark.asyncio
async def test_browser_driver_passes_strings_through_and_summarizes_live_objects() -> (
    None
):
    app = FastAPI()

    @app.get("/page")
    async def page() -> HTMLResponse:
        return HTMLResponse(_BOUNDS_HTML)

    async with serve_http_app(app) as base_url:
        implementations = builtin_implementations("tool-browser")
        driver = implementations.resolve(
            PluginImplementationReference(
                plugin=plugin_name("tool-browser"),
                module="driver",
                interface=_BrowserDriverModule,
            )
        ).BrowserDriver(implementations=implementations)
        context = MagicMock(spec=StepKernelCtx)
        context.context_id = "job-browser-bounds"
        context.run_id = "task-browser-bounds"
        context.deadline = actor_test_deadline()
        endpoint = urlsplit(base_url)
        assert endpoint.hostname is not None and endpoint.port is not None
        context.network_egress = endpoint_authority(
            rules=(
                endpoint_rule(
                    endpoint.hostname, endpoint.port, namespace=NetworkNamespace.HOST
                ),
            )
        )
        created = _JSON_OBJECT.validate_python(
            await registration_of(driver.ops(), "browser.create").provider({}, context)
        )
        browser_id = str(created["browser_id"])
        opened = _JSON_OBJECT.validate_python(
            await registration_of(driver.ops(), "browser.new_page").provider(
                {"browser_id": browser_id}, context
            )
        )
        page_id = str(opened["value"])
        identity = {"browser_id": browser_id, "page_id": page_id}

        async def call(operation: str, **arguments: object) -> JsonObject:
            answer = await registration_of(driver.ops(), operation).provider(
                _JSON_OBJECT.validate_python({**identity, "arguments": arguments}),
                context,
            )
            return _JSON_OBJECT.validate_python(answer)

        navigated = await call("browser.page.goto", url=f"{base_url}/page")
        assert navigated["value"] == {
            "url": f"{base_url}/page",
            "status": 200,
            "status_text": "OK",
            "ok": True,
        }
        # Every answer for a page carries what its synchronous attributes read now.
        assert navigated["page"] == {
            "url": f"{base_url}/page",
            "viewport_size": {"width": 1280, "height": 720},
            "is_closed": False,
        }
        assert navigated["pages"] == [page_id]

        # A str over the budget is passed through; show(value, offset=..., limit=...)
        # is the explicit display boundary when the Agent needs a page.
        blob = await registration_of(
            driver.ops(), "browser.locator.text_content"
        ).provider(
            {
                **identity,
                "chain": {
                    "steps": [{"method": "locator", "kwargs": {"selector": "#blob"}}]
                },
                "arguments": {},
            },
            context,
        )
        assert isinstance(blob, dict)
        assert blob["value"] == _BOUNDS_BLOB
        assert len(_BOUNDS_BLOB) > BROWSER_READ_CHAR_BUDGET
        script = await call(
            "browser.page.evaluate",
            expression=f"() => 'y'.repeat({BROWSER_READ_CHAR_BUDGET + 1})",
        )
        assert script["value"] == "y" * (BROWSER_READ_CHAR_BUDGET + 1)
        at_budget = await call(
            "browser.page.evaluate",
            expression=f"() => 'y'.repeat({BROWSER_READ_CHAR_BUDGET})",
        )
        assert at_budget["value"] == "y" * BROWSER_READ_CHAR_BUDGET

        # A structured read over the budget is never folded: the Host reports the size
        # of its JSON encoding and the Agent's own code raises.
        structured = await call(
            "browser.page.evaluate",
            expression=f"() => ['y'.repeat({BROWSER_READ_CHAR_BUDGET})]",
        )
        too_large = structured["too_large"]
        assert too_large == len(json.dumps(["y" * BROWSER_READ_CHAR_BUDGET]))
        assert len(json.dumps(structured)) < BROWSER_READ_CHAR_BUDGET

        # The three live-object reads answer with plain dicts, no headers, no bodies.
        console = (await call("browser.page.console_messages"))["value"]
        assert isinstance(console, list)
        assert any(
            isinstance(item, dict) and "probe-console" in str(item.get("text") or "")
            for item in console
        )
        assert isinstance(console[0], dict)
        assert set(console[0]) == {"type", "text", "url", "timestamp"}
        requests = (await call("browser.page.requests"))["value"]
        assert isinstance(requests, list)
        assert isinstance(requests[0], dict)
        assert set(requests[0]) == {"method", "url", "resource_type", "status"}
        assert any(
            isinstance(item, dict) and item.get("status") == 200 for item in requests
        )
        assert (await call("browser.page.page_errors"))["value"] == []

        closed = await call("browser.page.close")
        closed_page = closed["page"]
        assert isinstance(closed_page, dict)
        assert closed_page["is_closed"] is True
        assert closed["pages"] == []
        await registration_of(driver.ops(), "browser.close").provider(
            {"browser_id": browser_id}, context
        )
