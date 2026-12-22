"""Playwright equality of the production Handle and BrowserDriver, on real Chromium.

These assertions used to ride the live Host+Agent browser observation. They
compare the same calls on PageHandle (served by BrowserDriver) with
async_playwright on one local HTTP fixture. A fake page is not that equality.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import FunctionType
from typing import Protocol, runtime_checkable
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.browser_execution import BrowserAuthority
from helpers.builtin_plugins import builtin_implementations
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.tool_permission_enforcement import registration_of
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationOutcomeUnknown
from perdura.abi.execution.syscall_budget import SyscallCeiling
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
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.plugins.builtin.browser.browser import BrowserSession, PageHandle
from perdura.plugins.builtin.browser.browser_results import BROWSER_READ_CHAR_BUDGET
from perdura.plugins.builtin.browser.locator_replay import call_member
from perdura.plugins.builtin.browser.locator_surface_generated import LOCATOR_MEMBERS
from perdura.plugins.builtin.browser.operation_budget import (
    IN_STEP_BOUND_MS,
    native_timeout,
)
from perdura.plugins.builtin.browser.runtime_settings import read_browser_runtime_config
from perdura.primitive.identities import ContextId, InstanceId
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


@runtime_checkable
class _BrowserDriverModule(Protocol):
    def BrowserDriver(
        self,
        config: BrowserConfig | None = None,
        *,
        implementations: PluginImplementationResolver,
    ) -> PluginKernelOpRegistrar: ...


_CHAIN_BIG_TEXT_CHARS = 60_000
_PAGE_BIG_VALUE_CHARS = 60_000
_TIMEOUT_MESSAGE = re.compile(r"Timeout (\d+)ms exceeded")
_MATCHED = re.compile(r"(\d+) elements? matched")
_PAGE_READY_LOCATOR = "iframe >> internal:control=enter-frame >> button"
_PLAYWRIGHT_READY_LOCATOR = "#f >> internal:control=enter-frame >> button"
# Longer than a syscall that only reads local state may take, and well inside
# the class an in-Step browser call declares.
_INLINE_CEILING_SECONDS = SyscallCeiling.INLINE.seconds
assert _INLINE_CEILING_SECONDS is not None
_SLOWER_THAN_INLINE_MS = int(_INLINE_CEILING_SECONDS * 1000) + 500

_SNAPSHOT_PAGE_BODY = (
    b"<html><head><title>Snapshot Fixture</title></head><body><main>"
    b"<h1>Snapshot Fixture</h1>"
    b"<button type='button' onclick=\"window.clicks.push('go')\">Go</button>"
    b"<div style='cursor:pointer' onclick=\"window.clicks.push('card')\">Card</div>"
    b"<iframe src='/inner.html' title='Inner frame'></iframe>"
    b"<script>window.clicks = [];</script>"
    b"</main></body></html>"
)
_SNAPSHOT_INNER_BODY = (
    b"<html><body><button type='button' "
    b"onclick=\"parent.clicks.push('inner')\">Inner</button></body></html>"
)
_BIG_PAGE_BODY = (
    b"<html><head><title>Big Fixture</title></head><body><main>"
    + b"".join(b"<button>Item %04d</button>" % index for index in range(2500))
    + b"</main></body></html>"
)
_CHAIN_PAGE_BODY = (
    b"<html><head><title>Chain Fixture</title></head><body><main>"
    b"<button type='button' onclick=\"window.clicks.push('go')\">Go</button>"
    b"<button type='button' onclick=\"window.clicks.push('start')\">Start</button>"
    b"<div style='cursor:pointer' onclick=\"window.clicks.push('card')\">Card</div>"
    b"<ul><li><span>Yoga</span> 1h</li><li><span>Swim</span> 2h</li>"
    b"<li><span>Yoga</span> 3h</li></ul>"
    b"<iframe id='f' src='/inner.html'></iframe>"
    b"<pre id='big'>" + b"x" * _CHAIN_BIG_TEXT_CHARS + b"</pre>"
    b"<script>window.clicks = [];</script></main></body></html>"
)
_PAGE_ONE_BODY = (
    b"<html><head><title>Page One</title></head><body><main>"
    b"<h1>Page One</h1>"
    b"<a href='/page2.html'>Next page</a>"
    b"<input id='q' aria-label='Query'/>"
    b"<script>window.bigValue = 'x'.repeat("
    + str(_PAGE_BIG_VALUE_CHARS).encode()
    + b");"
    b"console.log('page-one-loaded'); fetch('/data.json?from=page-one');</script>"
    b"</main></body></html>"
)
_PAGE_TWO_BODY = (
    b"<html><head><title>Page Two</title></head><body><main>"
    b"<h1>Page Two</h1><a href='/page1.html'>Back</a></main></body></html>"
)
_PLAYWRIGHT_PAGE_BODY = (
    b"<html><head><title>Playwright Fixture</title></head><body><main>"
    b"<p id='plain'>plain</p>"
    b"<ul><li>one</li><li>two</li><li style='display:none'>three</li></ul>"
    b"<button id='hidden' style='display:none'>Hidden</button>"
    b"<iframe id='f' srcdoc='<button>Inner</button>'></iframe>"
    b"<script>window.clicks = [];"
    b"window.appear = function(id, label, ms) {"
    b" var show = function() {"
    b"  var button = document.createElement('button');"
    b"  button.textContent = label;"
    b"  button.addEventListener('click', function() { window.clicks.push(id); });"
    b"  document.body.appendChild(button);"
    b" };"
    b" if (ms) { setTimeout(show, ms); }"
    b" else { requestAnimationFrame(function() { requestAnimationFrame(show); }); }"
    b"};</script></main></body></html>"
)

_SLOW_PAGE_BODY = (
    b"<html><head><title>Slow Fixture</title></head><body><main>"
    b"<h1>Slow Fixture</h1></main></body></html>"
)

_FIXTURE_PAGES = {
    "/slow.html": _SLOW_PAGE_BODY,
    "/snapshot.html": _SNAPSHOT_PAGE_BODY,
    "/inner.html": _SNAPSHOT_INNER_BODY,
    "/big.html": _BIG_PAGE_BODY,
    "/chain.html": _CHAIN_PAGE_BODY,
    "/page1.html": _PAGE_ONE_BODY,
    "/page2.html": _PAGE_TWO_BODY,
    "/data.json": b'{"answer": 42}',
    "/playwright.html": _PLAYWRIGHT_PAGE_BODY,
}


class _PageFixture:
    def __init__(self) -> None:
        self._release_hung_requests = threading.Event()
        release_hung_requests = self._release_hung_requests

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == "/hang":
                    release_hung_requests.wait(timeout=120)
                    return
                if path == "/slow.html":
                    time.sleep(_SLOWER_THAN_INLINE_MS / 1000)
                body = _FIXTURE_PAGES.get(path, _SNAPSHOT_PAGE_BODY)
                content_type = (
                    "application/json"
                    if path.endswith(".json")
                    else "text/html; charset=utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _PageFixture:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._release_hung_requests.set()
        self._server.shutdown()
        self._server.server_close()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


@pytest.fixture
def page_fixture() -> Iterator[_PageFixture]:
    with _PageFixture() as fixture:
        yield fixture


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)


def _timeout_named(message: object) -> float:
    assert isinstance(message, str), message
    found = _TIMEOUT_MESSAGE.search(message)
    assert found is not None, message
    return int(found.group(1)) / 1000


def _failure(exc: BaseException) -> str:
    return type(exc).__name__ + ": " + str(exc)


@asynccontextmanager
async def _opened(
    tmp_path: Path, _fixture: _PageFixture, *, has_touch: bool | None = None
) -> AsyncIterator[tuple[BrowserSession, PageHandle, PluginKernelOpRegistrar]]:
    config = None
    if has_touch is not None:
        service = MagicMock()
        service.read_plugin_config_payload.return_value = {"has_touch": has_touch}
        service.read_secret_values.return_value = {}
        config = read_browser_runtime_config(service)
    implementations = builtin_implementations("tool-browser")
    driver = implementations.resolve(
        PluginImplementationReference(
            plugin=plugin_name("tool-browser"),
            module="driver",
            interface=_BrowserDriverModule,
        )
    ).BrowserDriver(config, implementations=implementations)
    kernel = MagicMock(spec=StepKernelCtx)
    kernel.context_id = "job-browser-parity"
    kernel.run_id = "task-browser-parity"
    kernel.deadline = actor_test_deadline()
    kernel.instance_id = InstanceId("browser-parity")
    authority = BrowserAuthority(
        owner=ContextId(kernel.context_id), instance_id=kernel.instance_id
    )
    for host in ("127.0.0.1", "0.0.0.0"):
        authority.grant(
            NetworkEndpointPermissionObject(
                instance_id=kernel.instance_id,
                namespace=NetworkNamespace.HOST,
                host=host,
                port=_fixture.port,
            ),
            PermissionLevel.READ_WRITE,
        )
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
        if operation == "file.show":
            return {"ok": True}
        return await registration_of(driver.ops(), operation).provider(payload, kernel)

    sandbox = MagicMock()
    sandbox.sys_call = sys_call
    sandbox.private = str(tmp_path)
    sandbox.tool_docs_snapshot = None
    set_sandbox_ctx(sandbox)
    try:
        session = BrowserSession(browser_id=browser_id)
        page = await session.new_page()
        assert isinstance(page, PageHandle)
        yield session, page, driver
    finally:
        _fixture._release_hung_requests.set()
        set_sandbox_ctx(None)
        if driver.holds({"browser_id": browser_id}, context_id=kernel.context_id):
            await driver.browser_close({"browser_id": browser_id}, kernel)


@asynccontextmanager
async def _playwright_page(fixture: _PageFixture, path: str) -> AsyncIterator[object]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(fixture.url(path))
            yield page
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_a_chain_clicks_the_element_the_same_calls_click_in_playwright(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/chain.html"))
        await page.get_by_role("button", name="Go").nth(0).click()
        await page.get_by_text("Card").click()
        await page.frame_locator("#f").get_by_role("button").click()
        clicks = await page.evaluate("window.clicks.join(',')")

    async with _playwright_page(page_fixture, "/chain.html") as raw:
        await raw.locator(_PAGE_READY_LOCATOR).wait_for()
        await raw.get_by_role("button", name="Go").nth(0).click()
        await raw.get_by_text("Card").click()
        await raw.frame_locator("#f").get_by_role("button").click()
        expected = await raw.evaluate("window.clicks.join(',')")

    assert clicks == expected == "go,card,inner"


@pytest.mark.asyncio
async def test_a_nested_locator_and_a_regex_select_what_they_select_in_playwright(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/chain.html"))
        yoga_count = await (
            page.get_by_role("listitem").filter(has=page.get_by_text("Yoga")).count()
        )
        regex_count = await page.get_by_role(
            "button", name=re.compile("go|start", re.I)
        ).count()
        verbose_raised = None
        try:
            await page.get_by_role("button", name=re.compile("go", re.X)).count()
        except BaseException as exc:
            verbose_raised = str(exc)

    async with _playwright_page(page_fixture, "/chain.html") as raw:
        await raw.locator(_PAGE_READY_LOCATOR).wait_for()
        expected_yoga = await (
            raw.get_by_role("listitem").filter(has=raw.get_by_text("Yoga")).count()
        )
        expected_regex = await raw.get_by_role(
            "button", name=re.compile("go|start", re.IGNORECASE)
        ).count()
        verbose_flag = None
        try:
            await raw.get_by_role("button", name=re.compile("go", re.VERBOSE)).count()
        except AssertionError as exc:
            verbose_flag = str(exc)

    assert yoga_count == expected_yoga == 2
    assert regex_count == expected_regex == 2
    assert isinstance(verbose_flag, str)
    assert verbose_raised is not None
    assert verbose_flag in verbose_raised


@pytest.mark.asyncio
async def test_reads_keep_playwrights_types_and_an_oversized_structured_read_raises(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/chain.html"))
        texts = await page.get_by_role("listitem").all_text_contents()
        items = await page.get_by_role("listitem").all()
        types = {
            "text_content": type(
                await page.get_by_role("button", name="Go").text_content()
            ).__name__,
            "count": type(await page.get_by_role("listitem").count()).__name__,
            "is_visible": type(
                await page.get_by_role("button", name="Go").is_visible()
            ).__name__,
            "all_text_contents": type(texts).__name__
            + "["
            + type(texts[0]).__name__
            + "]",
            "all": type(items).__name__ + "[" + type(items[0]).__name__ + "]",
        }
        second_item_text = await items[1].text_content()
        big_text_content = await page.locator("#big").text_content()
        big_inner_text = await page.evaluate("document.querySelector('#big').innerText")
        structured_raised = None
        try:
            await page.evaluate("[document.querySelector('#big').innerText]")
        except BaseException as exc:
            structured_raised = _failure(exc)
        big_still_counts = await page.locator("#big").count()

    async with _playwright_page(page_fixture, "/chain.html") as raw:
        await raw.locator(_PAGE_READY_LOCATOR).wait_for()
        expected_texts = list(await raw.get_by_role("listitem").all_text_contents())
        expected_second = await (await raw.get_by_role("listitem").all())[
            1
        ].text_content()

    assert types == {
        "text_content": "str",
        "count": "int",
        "is_visible": "bool",
        "all_text_contents": "list[str]",
        "all": "list[LocatorHandle]",
    }
    assert texts == expected_texts
    assert second_item_text == expected_second
    big_text = "x" * _CHAIN_BIG_TEXT_CHARS
    assert big_text_content == big_text
    assert big_inner_text == big_text_content
    assert structured_raised is not None
    assert structured_raised.startswith("ValueError")
    assert str(len(json.dumps([big_text], ensure_ascii=False))) in structured_raised
    assert str(BROWSER_READ_CHAR_BUDGET) in structured_raised
    assert "count()" in structured_raised
    assert big_still_counts == 1


@pytest.mark.asyncio
async def test_a_bad_argument_is_refused_before_the_call_and_a_failure_is_playwrights(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/chain.html"))
        await page.get_by_role("button", name="Go").nth(0).click()
        await page.get_by_text("Card").click()
        await page.frame_locator("#f").get_by_role("button").click()
        clicks = await page.evaluate("window.clicks.join(',')")
        unknown_raised = None
        try:
            await page.get_by_role("button", name="Go").click(nonexistent_option=1)
        except BaseException as exc:
            unknown_raised = _failure(exc)
        clicks_after = await page.evaluate("window.clicks.join(',')")
        absent_raised = None
        try:
            await page.get_by_role("button", name="Absent").click()
        except BaseException as exc:
            absent_raised = _failure(exc)

    async with _playwright_page(page_fixture, "/chain.html") as raw:
        unknown_option = None
        try:
            await raw.get_by_role("button", name="Go").click(
                **{"nonexistent_option": 1}
            )
        except TypeError as exc:
            unknown_option = str(exc)

    assert unknown_raised is not None
    assert isinstance(unknown_option, str)
    assert "nonexistent_option" in unknown_raised
    assert "click takes (" in unknown_raised
    assert "modifiers" in unknown_raised
    assert clicks_after == clicks
    assert absent_raised is not None
    assert _timeout_named(absent_raised) == IN_STEP_BOUND_MS / 1000
    assert 'get_by_role("button", name="Absent")' in absent_raised


@pytest.mark.asyncio
async def test_aria_snapshot_is_playwrights_own_text(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/snapshot.html"))
        whole = await page.aria_snapshot(mode="ai")
        scoped = await page.locator("h1").aria_snapshot(mode="ai")
        body_text = await page.evaluate("document.body.innerText")
        outer_html = await page.evaluate("document.documentElement.outerHTML")

    async with _playwright_page(page_fixture, "/snapshot.html") as raw:
        await raw.locator(_PAGE_READY_LOCATOR).wait_for()
        expected_whole = await raw.aria_snapshot(mode="ai")
        expected_scoped = await raw.locator("h1").aria_snapshot(mode="ai")
        expected_body = await raw.evaluate("document.body.innerText")
        expected_outer = await raw.evaluate("document.documentElement.outerHTML")

    assert whole == expected_whole
    assert scoped == expected_scoped
    assert len(str(scoped)) < len(whole)
    assert body_text == expected_body
    assert outer_html == expected_outer
    assert "Snapshot Fixture" in str(body_text)


@pytest.mark.asyncio
async def test_a_snapshot_ref_is_a_locator_on_the_page_and_inside_an_iframe(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/snapshot.html"))
        whole = await page.aria_snapshot(mode="ai")
        card_line = next(line for line in whole.splitlines() if "Card" in line)

        def ref_of(text: str, label: str) -> str:
            for line in text.splitlines():
                if label in line and "[ref=" in line:
                    return line.split("[ref=")[1].split("]")[0]
            raise AssertionError(f"no ref for {label!r} in {text!r}")

        await page.locator("aria-ref=" + ref_of(whole, "Card")).click()
        await page.locator("aria-ref=" + ref_of(whole, 'button "Inner"')).click()
        clicks = await page.evaluate("window.clicks.join(',')")

    assert "[cursor=pointer]" in card_line
    assert clicks == "card,inner"


@pytest.mark.asyncio
async def test_a_stale_ref_raises_inside_the_step_and_a_fresh_ref_acts(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/snapshot.html"))
        whole = await page.aria_snapshot(mode="ai")

        def ref_of(text: str, label: str) -> str:
            for line in text.splitlines():
                if label in line and "[ref=" in line:
                    return line.split("[ref=")[1].split("]")[0]
            raise AssertionError(f"no ref for {label!r} in {text!r}")

        card_ref = ref_of(whole, "Card")
        await page.locator("aria-ref=" + card_ref).click()
        await page.evaluate(
            "(function() { var card = document.querySelector('div');"
            " card.replaceWith(card.cloneNode(true)); })()"
        )
        stale_error = None
        try:
            await page.locator("aria-ref=" + card_ref).click()
        except BaseException as exc:
            stale_error = str(exc)
        clicks_after_stale = await page.evaluate("window.clicks.join(',')")
        fresh = await page.aria_snapshot(mode="ai")
        fresh_card_ref = ref_of(fresh, "Card")
        await page.locator("aria-ref=" + fresh_card_ref).click()
        clicks_after_fresh = await page.evaluate("window.clicks.join(',')")

    assert isinstance(stale_error, str)
    assert _timeout_named(stale_error) == IN_STEP_BOUND_MS / 1000
    assert clicks_after_stale == "card"
    assert fresh_card_ref != card_ref
    assert clicks_after_fresh == "card,card"


@pytest.mark.asyncio
async def test_a_page_snapshot_longer_than_the_budget_is_kept_and_a_missing_scope_raises(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (session, _page, _driver):
        big_page = await session.new_page()
        await big_page.goto(page_fixture.url("/big.html"))
        big_snapshot = await big_page.aria_snapshot(mode="ai")
        page = await session.new_page()
        await page.goto(page_fixture.url("/snapshot.html"))
        missing_error = None
        try:
            await page.locator("#nothing").aria_snapshot(mode="ai")
        except BaseException as exc:
            missing_error = str(exc)

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            raw_big = await browser.new_page()
            await raw_big.goto(page_fixture.url("/big.html"))
            expected_big = await raw_big.aria_snapshot(mode="ai")
            raw = await browser.new_page()
            await raw.goto(page_fixture.url("/snapshot.html"))
            expected_missing = None
            try:
                await raw.locator("#nothing").aria_snapshot(mode="ai")
            except PlaywrightError as exc:
                expected_missing = str(exc)
        finally:
            await browser.close()

    assert isinstance(expected_big, str)
    assert len(expected_big) > BROWSER_READ_CHAR_BUDGET
    assert big_snapshot == expected_big
    assert isinstance(missing_error, str)
    assert expected_missing is not None
    assert expected_missing in missing_error


@pytest.mark.asyncio
async def test_navigation_is_playwrights_goto_reload_and_history(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    base = page_fixture.url("")
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/page1.html"), wait_until="domcontentloaded")
        url_after_goto = page.url
        title = await page.title()
        await page.reload()
        url_after_reload = page.url
        await page.get_by_role("link", name="Next page").click()
        url_after_link = page.url
        await page.go_back()
        url_after_go_back = page.url
        await page.go_forward()
        url_after_go_forward = page.url
        never_answers = None
        try:
            await page.goto(page_fixture.url("/hang"))
        except BaseException as exc:
            never_answers = _failure(exc)
        url_after_failed_goto = page.url

    assert url_after_goto == f"{base}/page1.html"
    assert title == "Page One"
    assert url_after_reload == f"{base}/page1.html"
    assert url_after_link == f"{base}/page2.html"
    assert url_after_go_back == f"{base}/page1.html"
    assert url_after_go_forward == f"{base}/page2.html"
    assert never_answers is not None
    assert _timeout_named(never_answers) == IN_STEP_BOUND_MS / 1000
    assert url_after_failed_goto == url_after_go_forward


@pytest.mark.asyncio
async def test_state_attributes_are_refreshed_by_every_operation_result(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    base = page_fixture.url("")
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        blank_url = page.url
        blank_is_closed = page.is_closed()
        await page.goto(page_fixture.url("/page1.html"))
        url_after_goto = page.url
        viewport_default = page.viewport_size
        await page.set_viewport_size({"width": 500, "height": 400})
        viewport_after_set = page.viewport_size
        await page.get_by_role("link", name="Next page").click()
        url_after_link = page.url
        too_long = None
        try:
            await page.goto(page_fixture.url("/hang"), timeout=2000)
        except BaseException as exc:
            too_long = _failure(exc)

    assert blank_url == "about:blank"
    assert blank_is_closed is False
    assert viewport_default != viewport_after_set
    assert viewport_after_set == {"width": 500, "height": 400}
    assert url_after_goto == f"{base}/page1.html"
    assert url_after_link == f"{base}/page2.html"
    assert too_long is not None
    assert "timeout" in too_long
    assert "unexpected" in too_long.lower()


@pytest.mark.asyncio
async def test_the_page_snapshot_is_aria_snapshot_with_playwrights_modes(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    base = page_fixture.url("")
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/page1.html"))
        await page.aria_snapshot(mode="default")
        ai = await page.aria_snapshot(mode="ai")
        omitted = await page.aria_snapshot()
        link_ref = None
        for line in ai.splitlines():
            if "Next page" in line and "[ref=" in line:
                link_ref = line.split("[ref=")[1].split("]")[0]
        assert link_ref is not None
        await page.locator("aria-ref=" + link_ref).click()
        url_after_ref_click = page.url

    assert "[ref=" in ai
    assert "[ref=" in omitted
    assert url_after_ref_click == f"{base}/page2.html"


@pytest.mark.asyncio
async def test_live_object_results_come_back_as_plain_summaries(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    base = page_fixture.url("")
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/page1.html"))
        messages = await page.console_messages()
        requests = await page.requests()
        errors = await page.page_errors()

    assert "page-one-loaded" in [message["text"] for message in messages]
    assert f"{base}/data.json?from=page-one" in [request["url"] for request in requests]
    assert sorted(messages[0]) == ["text", "timestamp", "type", "url"]
    assert sorted(requests[0]) == ["method", "resource_type", "status", "url"]
    assert errors == []


@pytest.mark.asyncio
async def test_the_session_is_a_context_with_new_page_and_pages(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    base = page_fixture.url("")
    async with _opened(tmp_path, page_fixture) as (session, page, _driver):
        pages_after_new_page = [held.page_id for held in session.pages]
        await page.goto(page_fixture.url("/page1.html"))
        second = await session.new_page()
        await second.goto(page_fixture.url("/page2.html"))
        pages_urls = sorted(held.url for held in session.pages)
        pages_are_the_handles = [held.page_id for held in session.pages] == [
            page.page_id,
            second.page_id,
        ]
        await second.close()
        second_is_closed = second.is_closed()
        pages_after_close = [held.page_id for held in session.pages]

    assert pages_after_new_page == [page.page_id]
    assert pages_are_the_handles is True
    assert pages_urls == sorted([f"{base}/page1.html", f"{base}/page2.html"])
    assert second_is_closed is True
    assert pages_after_close == [page.page_id]


@pytest.mark.asyncio
async def test_evaluate_reads_the_dom_and_keeps_a_string_over_the_read_bound(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/page1.html"))
        evaluate_with_arg = await page.evaluate("(x) => x + 1", 41)
        inner_text = await page.evaluate("document.body.innerText")
        inner_html = await page.evaluate("document.body.innerHTML")
        outer_html = await page.evaluate("document.documentElement.outerHTML")
        evaluate_over_budget = await page.evaluate("window.bigValue")
        structured_raised = None
        try:
            await page.evaluate("[window.bigValue]")
        except BaseException as exc:
            structured_raised = _failure(exc)

    assert evaluate_with_arg == 42
    assert isinstance(inner_text, str)
    assert isinstance(inner_html, str)
    assert isinstance(outer_html, str)
    assert "Page One" in inner_text
    assert "<h1>Page One</h1>" in inner_html
    assert inner_html in outer_html
    assert evaluate_over_budget == "x" * _PAGE_BIG_VALUE_CHARS
    assert structured_raised is not None
    assert structured_raised.startswith("ValueError")
    assert (
        str(len(json.dumps(["x" * _PAGE_BIG_VALUE_CHARS], ensure_ascii=False)))
        in structured_raised
    )
    assert str(BROWSER_READ_CHAR_BUDGET) in structured_raised


@pytest.mark.asyncio
async def test_a_member_that_is_not_offered_says_why_and_names_what_to_use(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (session, page, _driver):
        await page.goto(page_fixture.url("/page1.html"))
        raised: dict[str, str] = {}
        for name, make in (
            ("navigate", lambda: page.navigate(page_fixture.url("/page1.html"))),
            ("get_url", lambda: page.get_url()),
            ("snapshot", lambda: page.snapshot()),
            ("network_requests", lambda: page.network_requests()),
            ("open_tab", lambda: session.open_tab(page_fixture.url("/page1.html"))),
            ("list_tabs", lambda: session.list_tabs()),
            ("page_inner_html", lambda: page.inner_html("main")),
            ("route", lambda: page.route("**/*", None)),
            ("page_click", lambda: page.click("#q")),
            ("page_text_content", lambda: page.text_content("h1")),
            ("page_drag_and_drop", lambda: page.drag_and_drop("#q", "#q")),
        ):
            try:
                await make()
            except BaseException as exc:
                raised[name] = _failure(exc)
        locator_click = await page.locator("#q").click()
        locator_text_content = await page.locator("h1").text_content()
        locator_drag_to = await page.locator("#q").drag_to(page.locator("#q"))

    assert "route" in raised["route"]
    assert "use goto(url)" in raised["navigate"]
    assert "read the url attribute" in raised["get_url"]
    assert "use aria_snapshot(" in raised["snapshot"]
    assert "use requests()" in raised["network_requests"]
    assert "use new_page()" in raised["open_tab"]
    assert "read the pages attribute" in raised["list_tabs"]
    for member, key in (
        ("click", "page_click"),
        ("text_content", "page_text_content"),
        ("inner_html", "page_inner_html"),
        ("drag_and_drop", "page_drag_and_drop"),
    ):
        refusal = f"AttributeError: PageHandle.{member} {PageHandle.refusals[member]}"
        assert raised[key] == refusal, member
    assert locator_click is None
    assert locator_text_content == "Page One"
    assert locator_drag_to is None


@pytest.mark.asyncio
async def test_an_action_takes_the_scroll_option_and_frame_locator_needs_no_selector(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/chain.html"))
        await page.get_by_role("button", name="Go").click(scroll="none")
        await page.get_by_text("Card").click(scroll="auto")
        clicks = await page.evaluate("window.clicks.join(',')")
        frame_button_text = (
            await page.frame_locator()
            .get_by_role("button", name="Inner")
            .text_content()
        )

    assert clicks == "go,card"
    assert frame_button_text == "Inner"


@pytest.mark.asyncio
async def test_a_webp_screenshot_is_saved_as_the_image_it_is(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/chain.html"))
        webp_path = await page.screenshot(type="webp")
        png_path = await page.screenshot()

    assert str(webp_path).endswith(".webp")
    assert str(webp_path).startswith(str(tmp_path))
    webp_header = Path(str(webp_path)).read_bytes()[:12]
    assert (webp_header[:4].decode("ascii"), webp_header[8:12].decode("ascii")) == (
        "RIFF",
        "WEBP",
    )
    assert str(png_path).endswith(".png")
    assert Path(str(png_path)).read_bytes()[:4].hex() == "89504e47"


@pytest.mark.asyncio
async def test_a_browser_timeout_covers_a_button_that_appears_inside_the_window(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/playwright.html"))
        await page.evaluate("window.appear('late', 'Late')")
        await page.get_by_role("button", name="Late").click()
        clicks = await page.evaluate("window.clicks.join(',')")

    assert clicks == "late"


@pytest.mark.asyncio
async def test_a_control_that_appears_after_the_inline_ceiling_is_clicked_in_the_call(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    """BROWSER-SETTLE-002, for an action."""
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/playwright.html"))
        await page.evaluate(f"window.appear('late', 'Late', {_SLOWER_THAN_INLINE_MS})")
        await page.get_by_role("button", name="Late").click()
        clicks = await page.evaluate("window.clicks.join(',')")

    assert clicks == "late"


@pytest.mark.asyncio
async def test_a_navigation_slower_than_the_inline_ceiling_completes_in_the_call(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    """BROWSER-SETTLE-002, for a navigation."""
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/slow.html"))
        url_after_goto = page.url
        title = await page.title()

    assert url_after_goto == page_fixture.url("/slow.html")
    assert title == "Slow Fixture"


@pytest.mark.asyncio
async def test_an_in_step_timeout_past_the_bound_is_refused_naming_the_durable_call(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/playwright.html"))
        await page.evaluate("window.appear('late', 'Late')")
        await page.get_by_role("button", name="Late").click()
        over_bound_click = None
        try:
            await page.get_by_role("button", name="Late").click(timeout=5000)
        except BaseException as exc:
            over_bound_click = _failure(exc)
        zero_click = None
        try:
            await page.get_by_role("button", name="Late").click(timeout=0)
        except BaseException as exc:
            zero_click = _failure(exc)
        over_bound_goto = None
        try:
            await page.goto(page_fixture.url("/playwright.html"), timeout=30000)
        except BaseException as exc:
            over_bound_goto = _failure(exc)
        clicks_after_refusals = await page.evaluate("window.clicks.join(',')")

    assert over_bound_click is not None
    assert "timeout" in over_bound_click
    assert "unexpected" in over_bound_click.lower()
    assert zero_click is not None
    assert "timeout" in zero_click
    assert "unexpected" in zero_click.lower()
    assert over_bound_goto is not None
    assert "timeout" in over_bound_goto
    assert "unexpected" in over_bound_goto.lower()
    assert clicks_after_refusals == "late"


@pytest.mark.asyncio
async def test_an_in_step_playwright_timeout_says_what_did_not_happen(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/playwright.html"))
        absent = None
        try:
            await page.get_by_role("button", name="Absent").click()
        except BaseException as exc:
            absent = _failure(exc)
        hidden = None
        try:
            await page.locator("#hidden").click()
        except BaseException as exc:
            hidden = _failure(exc)

    assert absent is not None
    absent_matched = _MATCHED.search(absent)
    assert absent_matched is not None, absent
    assert absent_matched.group(1) == "0"
    assert 'get_by_role("button", name="Absent")' in absent
    assert hidden is not None
    hidden_matched = _MATCHED.search(hidden)
    assert hidden_matched is not None, hidden
    assert hidden_matched.group(1) == "1"
    assert "wait_for(" in hidden


@pytest.mark.asyncio
async def test_playwrights_chain_properties_are_attributes_that_behave_as_its_own(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/playwright.html"))
        items = page.locator("li")
        first_text = await items.first.text_content()
        last_text = await items.last.text_content()
        visible_count = await items.visible.count()
        frame_text = (
            await page.locator("#f").content_frame.get_by_role("button").text_content()
        )
        not_a_frame = None
        try:
            await page.locator("#plain").content_frame.get_by_role("button").count()
        except BaseException as exc:
            not_a_frame = _failure(exc)
        first_is_nth_0 = items.first.chain == items.nth(0).chain

    async with _playwright_page(page_fixture, "/playwright.html") as raw:
        await raw.locator(_PLAYWRIGHT_READY_LOCATOR).wait_for()
        raw_items = raw.locator("li")
        expected = {
            "first_text": await raw_items.first.text_content(),
            "last_text": await raw_items.last.text_content(),
            "visible_count": await raw_items.visible.count(),
            "frame_text": await raw.locator("#f")
            .content_frame.get_by_role("button")
            .text_content(),
        }
        expected_not_a_frame = None
        try:
            await raw.locator("#plain").content_frame.get_by_role("button").count()
        except PlaywrightError as exc:
            expected_not_a_frame = str(exc)

    assert first_text == expected["first_text"]
    assert last_text == expected["last_text"]
    assert visible_count == expected["visible_count"]
    assert frame_text == expected["frame_text"]
    assert first_is_nth_0 is True
    assert isinstance(expected_not_a_frame, str)
    assert not_a_frame is not None
    assert expected_not_a_frame.splitlines()[0] in not_a_frame


@pytest.mark.asyncio
async def test_the_markup_reads_are_playwrights_and_the_selector_form_is_refused(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/playwright.html"))
        content = await page.content()
        locator_inner_html = await page.locator("main").inner_html()
        page_inner_html = None
        try:
            await page.inner_html("main")
        except BaseException as exc:
            page_inner_html = _failure(exc)

    async with _playwright_page(page_fixture, "/playwright.html") as raw:
        await raw.locator(_PLAYWRIGHT_READY_LOCATOR).wait_for()
        expected_content = await raw.content()
        expected_inner = await raw.locator("main").inner_html()

    assert content == expected_content
    assert locator_inner_html == expected_inner
    assert page_inner_html is not None
    assert page_inner_html.startswith("AttributeError")
    assert "locator(selector).inner_html(" in page_inner_html


@pytest.mark.asyncio
async def test_input_device_properties_drive_their_own_page(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, _driver):
        await page.goto(page_fixture.url("/page1.html"))
        keyboard = page.keyboard
        assert keyboard.identity_data() == page.keyboard.identity_data()
        await page.get_by_role("textbox").focus()
        assert await keyboard.insert_text("中文") is None
        await keyboard.down("Shift")
        await keyboard.press("a", delay=1)
        await keyboard.up("Shift")
        await keyboard.type("bc", delay=1)
        await page.mouse.move(20, 20, steps=2)
        await page.mouse.down()
        await page.mouse.up()
        await page.mouse.click(20, 20, delay=1)
        await page.mouse.dblclick(20, 20, delay=1)
        await page.mouse.wheel(0, 10)
        observed_text = await page.get_by_role("textbox").input_value()
        await page.close()
        with pytest.raises(Exception):
            await keyboard.press("x")

    async with _playwright_page(page_fixture, "/page1.html") as raw:
        await raw.get_by_role("textbox").focus()
        await raw.keyboard.insert_text("中文")
        await raw.keyboard.down("Shift")
        await raw.keyboard.press("a", delay=1)
        await raw.keyboard.up("Shift")
        await raw.keyboard.type("bc", delay=1)
        assert observed_text == await raw.get_by_role("textbox").input_value()


@pytest.mark.asyncio
@pytest.mark.parametrize("device", ["keyboard", "mouse"])
async def test_uncertain_input_ends_only_its_page_without_residual_sibling_input(
    tmp_path: Path, page_fixture: _PageFixture, device: str
) -> None:
    async with _opened(tmp_path, page_fixture) as (session, page, _driver):
        sibling = await session.new_page()
        await sibling.goto(page_fixture.url("/page1.html"))
        await sibling.evaluate("""() => {
            window.inputs = [];
            for (const name of ['keydown', 'keyup', 'mousedown', 'mouseup']) {
                document.addEventListener(name, e => window.inputs.push(
                    [e.type, e.key || '', e.shiftKey, e.ctrlKey, e.altKey, e.metaKey, e.buttons]));
            }
        }""")
        await page.goto(page_fixture.url("/page1.html"))
        await page.keyboard.down("Shift")
        await page.keyboard.down("Control")
        await page.mouse.down()
        remote_delay_ms = IN_STEP_BOUND_MS + 1000
        # The remote input can end no earlier than its own delay after it was
        # issued; this is a lower bound on that instant, not a wait budget.
        remote_input_ends_at = time.monotonic() + remote_delay_ms / 1000
        with pytest.raises(OperationOutcomeUnknown):
            if device == "keyboard":
                await page.keyboard.press("a", delay=remote_delay_ms)
            else:
                await page.mouse.click(20, 20, delay=remote_delay_ms)
        assert await sibling.title() == "Page One"
        await sibling.get_by_role("textbox").focus()
        await sibling.keyboard.press("b")
        await sibling.mouse.click(20, 20)
        observed = await sibling.evaluate("window.inputs")
        assert observed == [
            ["keydown", "b", False, False, False, False, None],
            ["keyup", "b", False, False, False, False, None],
            ["mousedown", "", False, False, False, False, 1],
            ["mouseup", "", False, False, False, False, 0],
        ]
        assert await sibling.get_by_role("textbox").input_value() == "b"
        # Cross the abandoned input's remote delay, measured from its issue,
        # before exercising input again.
        await asyncio.sleep(max(0.0, remote_input_ends_at - time.monotonic()) + 0.1)
        await sibling.get_by_role("textbox").focus()
        await sibling.keyboard.press("c")
        assert await sibling.get_by_role("textbox").input_value() == "bc"
        assert [p.page_id for p in session.pages] == [sibling.page_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_touch", [False, True])
async def test_touch_is_enabled_only_by_production_configuration(
    tmp_path: Path, page_fixture: _PageFixture, has_touch: bool
) -> None:
    async with _opened(tmp_path, page_fixture, has_touch=has_touch) as (
        session,
        page,
        _driver,
    ):
        await page.goto(page_fixture.url("/page1.html"))
        await page.evaluate(
            "window.touches = []; document.addEventListener('touchstart', e => window.touches.push([e.touches[0].clientX, e.touches[0].clientY]))"
        )
        if has_touch:
            assert await page.touchscreen.tap(20, 30) is None
            assert await page.evaluate("window.touches") == [[20, 30]]
        else:
            with pytest.raises(PlaywrightError, match="hasTouch"):
                await page.touchscreen.tap(20, 30)
            assert await (await session.new_page()).title() == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "arguments"),
    [
        ("browser.keyboard.press", {"key": "x"}),
        ("browser.mouse.click", {"x": 10, "y": 10}),
        ("browser.touchscreen.tap", {"x": 10, "y": 10}),
    ],
)
async def test_input_devices_refuse_a_foreign_context_identity(
    tmp_path: Path,
    page_fixture: _PageFixture,
    operation: str,
    arguments: dict[str, object],
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, driver):
        foreign = MagicMock(spec=StepKernelCtx)
        foreign.context_id = "foreign-context"
        foreign.run_id = "foreign-execution"
        foreign.deadline = actor_test_deadline()
        with pytest.raises(RuntimeError, match="access denied"):
            await registration_of(driver.ops(), operation).provider(
                {**page.identity_data(), "arguments": arguments},
                foreign,
            )
        assert await page.title() == ""


@pytest.mark.asyncio
async def test_cancelling_input_closes_its_page_before_control_returns(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (session, page, _driver):
        sibling = await session.new_page()
        await sibling.goto(page_fixture.url("/page1.html"))
        await sibling.evaluate("""window.keys = [];
            document.addEventListener('keydown', e => window.keys.push(
                [e.key, e.shiftKey, e.ctrlKey, e.altKey, e.metaKey]));""")
        await page.keyboard.down("Shift")
        # This deadline triggers cancellation; elapsed time is not an assertion.
        with pytest.raises(TimeoutError), anyio.fail_after(0.1):
            await page.keyboard.press("a", delay=IN_STEP_BOUND_MS + 1000)
        await sibling.get_by_role("textbox").focus()
        await sibling.keyboard.press("b")
        assert await sibling.evaluate("window.keys") == [
            ["b", False, False, False, False]
        ]
        assert [live.page_id for live in session.pages] == [sibling.page_id]


@pytest.mark.asyncio
async def test_releasing_a_context_closes_its_retained_browser_pages(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (session, page, driver):
        owner = MagicMock(spec=StepKernelCtx)
        owner.context_id = "job-browser-parity"
        owner.run_id = "task-browser-parity"
        owner.network_egress = MagicMock()
        resource = await driver.open({"connect_id": session.browser_id}, owner)
        browser = resource.page(page.page_id).context.browser
        assert browser is not None
        assert browser.is_connected()
        await driver.release_context(ContextId("job-browser-parity"))
        assert not browser.is_connected()
        assert not driver.holds(
            page.identity_data(), context_id=ContextId("job-browser-parity")
        )


@pytest.mark.asyncio
async def test_a_reused_browser_authorizes_network_with_the_current_execution(
    tmp_path: Path, page_fixture: _PageFixture
) -> None:
    async with _opened(tmp_path, page_fixture) as (_session, page, driver):
        origin = f"http://0.0.0.0:{page_fixture.port}"
        goto = page.goto
        assert isinstance(goto, FunctionType)
        pending = goto(f"{origin}/page1.html")
        assert inspect.isawaitable(pending)
        await pending
        successor = MagicMock(spec=StepKernelCtx)
        successor.context_id = "job-browser-parity"
        successor.run_id = "successor-execution"
        successor.deadline = actor_test_deadline()
        successor.instance_id = InstanceId("browser-parity")

        class SuccessorAuthority(BrowserAuthority):
            async def lineage(self, context_id):
                base = await super().lineage(context_id)
                return base.model_copy(
                    update={"network": False, "approval": ApprovalPolicy.NEVER}
                )

        successor_authority = SuccessorAuthority(
            owner=ContextId(successor.context_id), instance_id=successor.instance_id
        )
        successor.require_permissions = successor_authority.require_permissions
        successor.network_egress = TaskEgressAuthority(
            admission=successor_authority,
            instance_id=successor.instance_id,
        )

        async def navigate() -> None:
            with pytest.raises(NetworkEgressDenied):
                await registration_of(driver.ops(), "browser.page.goto").provider(
                    {
                        **page.identity_data(),
                        "arguments": {"url": f"{origin}/page2.html"},
                    },
                    successor,
                )

        await asyncio.gather(navigate(), navigate())


@pytest.mark.asyncio
async def test_native_browser_replay_stops_at_the_selected_playwright_limit(
    page_fixture: _PageFixture,
) -> None:
    member = next(member for member in LOCATOR_MEMBERS if member.name == "inner_text")
    chain = {"steps": [{"method": "locator", "kwargs": {"selector": "#native-late"}}]}
    async with _playwright_page(page_fixture, "/playwright.html") as raw:
        with pytest.raises(TimeoutError, match="Timeout"):
            await call_member(
                raw,
                member,
                chain=chain,
                arguments={},
                deadline=LocalDeadline.idle_only(),
                native_limit=native_timeout(None, call=member.operation, setting=0.1),
            )

        await raw.evaluate(
            "setTimeout(() => {const e = document.createElement('div'); "
            "e.id = 'native-late'; e.textContent = 'arrived'; document.body.append(e)}, 300)"
        )
        result = await call_member(
            raw,
            member,
            chain=chain,
            arguments={"timeout": 2000},
            deadline=LocalDeadline.idle_only(),
            native_limit=native_timeout(2000, call=member.operation, setting=0.1),
        )
        assert result["value"] == "arrived"
