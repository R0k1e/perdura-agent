"""What a page reads locally, and the time its calls may take.

Scenarios BROWSER-PAGE-ALIGN-003-STATE-PROPERTIES-ARE-REFRESHED-BY-EVERY-OPERATION
and -007-SESSION-IS-A-CONTEXT at the seam the public traversal cannot afford to
repeat: the sandbox refreshes a page's attributes and a session's `pages` from
each Host answer, a locator of the page included, and the Host gives a
navigation, a wait and an action the time their kind needs, never Playwright's
own default.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import (
    MIN_SECONDS,
    RESERVE_SECONDS,
    SyscallCeiling,
)
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.plugins.builtin.browser.browser import BrowserSession, PageHandle
from perdura.plugins.builtin.browser.browser_summaries import SUMMARIZED_MEMBERS
from perdura.plugins.builtin.browser.locator_members import (
    LocatorMember,
    ResultAdapter,
)
from perdura.plugins.builtin.browser.locator_replay import (
    call_member,
    condition_held_at_start,
)
from perdura.plugins.builtin.browser.locator_surface_generated import (
    LOCATOR_MEMBERS,
    PAGE_MEMBERS,
)
from perdura.plugins.builtin.browser.operation_budget import (
    IN_STEP_BOUND_MS,
    BrowserCallNotFinished,
    durable_counterpart,
    native_timeout,
)
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

_ACTION_CAP_MS = IN_STEP_BOUND_MS


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)


def _answer(
    value: object = None,
    *,
    url: str = "about:blank",
    pages: tuple[str, ...] = ("page-1",),
    viewport: dict[str, int] | None = None,
    closed: bool = False,
) -> dict[str, object]:
    return {
        "value": value,
        "page": {"url": url, "viewport_size": viewport, "is_closed": closed},
        "pages": list(pages),
    }


def _context(*replies: object) -> MagicMock:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(side_effect=replies)
    set_sandbox_ctx(ctx)
    return ctx


async def _opened_session_and_page(ctx_replies: tuple[object, ...]):
    _context(_answer("page-1", pages=("page-1",)), *ctx_replies)
    session = BrowserSession(browser_id="browser-1")
    page = await session.new_page()
    assert isinstance(page, PageHandle)
    return session, page


@pytest.mark.asyncio
async def test_new_page_mints_a_handle_that_session_pages_lists() -> None:
    """BROWSER-PAGE-ALIGN-007: new_page takes no URL and pages lists the live pages."""
    session, page = await _opened_session_and_page(())

    assert (page.browser_id, page.page_id) == ("browser-1", "page-1")
    assert page.url == "about:blank"
    assert session.pages == [page]
    assert session.pages[0] is page
    assert not page.is_closed()


@pytest.mark.asyncio
async def test_an_answer_for_a_call_on_the_page_refreshes_its_attributes() -> None:
    _session, page = await _opened_session_and_page(
        (
            _answer(url="http://a.test/one"),
            _answer(url="http://a.test/two", viewport={"width": 500, "height": 400}),
        )
    )

    await page.goto("http://a.test/one")
    assert page.url == "http://a.test/one"
    await page.set_viewport_size({"width": 500, "height": 400})

    assert page.url == "http://a.test/two"
    assert page.viewport_size == {"width": 500, "height": 400}


@pytest.mark.asyncio
async def test_an_answer_for_a_call_on_a_locator_of_the_page_refreshes_the_page() -> (
    None
):
    """A click that navigates is a call on a locator, and the page it came from reads it."""
    _session, page = await _opened_session_and_page(
        (_answer(url="http://a.test/after-click"),)
    )
    link = page.get_by_role("link", name="Next")

    await link.click()

    assert page.url == "http://a.test/after-click"


@pytest.mark.asyncio
async def test_a_locator_made_from_a_locator_still_refreshes_the_page() -> None:
    _session, page = await _opened_session_and_page(
        (_answer(value=2, url="http://a.test/counted"),)
    )
    items = page.get_by_role("list").get_by_role("listitem")

    assert await items.count() == 2
    assert page.url == "http://a.test/counted"


@pytest.mark.asyncio
async def test_a_page_that_closes_is_closed_and_leaves_session_pages() -> None:
    session, page = await _opened_session_and_page(
        (_answer(url="about:blank", pages=(), closed=True),)
    )

    await page.close()

    assert page.is_closed()
    assert session.pages == []


@pytest.mark.asyncio
async def test_a_page_the_host_reports_that_the_agent_never_opened_is_adopted() -> None:
    """A popup opened by the page itself is in pages after the next operation."""
    session, page = await _opened_session_and_page(
        (_answer(pages=("page-1", "popup-1")),)
    )

    await page.title()

    assert [held.page_id for held in session.pages] == ["page-1", "popup-1"]
    assert session.pages[0] is page


@pytest.mark.asyncio
async def test_a_page_that_closed_itself_is_closed_at_the_next_operation() -> None:
    session, page = await _opened_session_and_page(
        (_answer(pages=("page-1", "popup-1")), _answer(pages=("page-1",)))
    )
    await page.title()
    popup = session.pages[1]

    await page.title()

    assert popup.is_closed()
    assert session.pages == [page]


# -- The Host: the time a call may take is what its kind needs.


class _FakePlaywright:
    """Records the keyword arguments a Playwright member was called with."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def locator(self, **_kwargs: object) -> _FakePlaywright:
        """Playwright answers a chain step synchronously, with the Locator."""
        return self

    def on(self, _event: str, _listener: object) -> None:
        """A navigation listens for its page's load; this page never loads."""

    def remove_listener(self, _event: str, _listener: object) -> None:
        """Playwright detaches a listener synchronously."""

    def __getattr__(self, name: str):
        async def call(**kwargs: object) -> None:
            self.calls.append((name, kwargs))

        return call


# One chain step, so an action is reached the way the Agent reaches it.
_ONE_LOCATOR: dict[str, object] = {
    "steps": [{"method": "locator", "kwargs": {"selector": "#a"}}]
}


def _member(name: str) -> LocatorMember:
    return next(member for member in PAGE_MEMBERS if member.name == name)


def _locator_member(name: str) -> LocatorMember:
    return next(member for member in LOCATOR_MEMBERS if member.name == name)


async def _called_with(
    member: LocatorMember,
    arguments: dict[str, object],
    *,
    chain: object,
    remaining_seconds: float,
) -> dict[str, object]:
    page = _FakePlaywright()
    deadline = LocalDeadline(anyio.current_time() + remaining_seconds)

    await call_member(
        page,
        member,
        chain=chain,
        arguments=arguments,
        deadline=deadline,
    )

    ((_name, kwargs),) = page.calls
    return kwargs


async def _timeout_of(
    name: str, arguments: dict[str, object], *, remaining_seconds: float = 60.0
) -> object:
    kwargs = await _called_with(
        _member(name), arguments, chain=None, remaining_seconds=remaining_seconds
    )
    return kwargs["timeout"]


async def _locator_timeout_of(
    name: str, arguments: dict[str, object], *, remaining_seconds: float = 60.0
) -> object:
    kwargs = await _called_with(
        _locator_member(name),
        arguments,
        chain=_ONE_LOCATOR,
        remaining_seconds=remaining_seconds,
    )
    return kwargs["timeout"]


@pytest.mark.asyncio
async def test_a_call_with_no_timeout_gets_the_time_its_kind_needs() -> None:
    """In-Step calls get the in-Step bound."""
    assert await _timeout_of("goto", {"url": "http://a.test/"}) == _ACTION_CAP_MS
    assert await _timeout_of("reload", {}) == _ACTION_CAP_MS
    assert await _locator_timeout_of("click", {}) == _ACTION_CAP_MS


@pytest.mark.asyncio
async def test_a_named_in_step_timeout_is_a_signature_error() -> None:
    """INLINE-TIMEOUT-UNEXPECTED: the Agent cannot pass timeout on INLINE calls."""
    with pytest.raises(TypeError, match="timeout"):
        await _locator_timeout_of("click", {"timeout": 500})
    with pytest.raises(TypeError, match="timeout"):
        await _timeout_of("goto", {"url": "http://a.test/", "timeout": 2000})


@pytest.mark.asyncio
async def test_native_browser_timeout_uses_the_effective_operation_limit() -> None:
    page = _FakePlaywright()
    member = _member("goto")
    deadline = LocalDeadline.idle_only()
    limit = native_timeout(2000, call=member.operation, setting=10)
    await call_member(
        page,
        member,
        chain=None,
        arguments={"url": "http://a.test/", "timeout": 2000},
        deadline=deadline,
        native_limit=limit,
    )
    ((_name, kwargs),) = page.calls
    assert 1900 < kwargs["timeout"] <= 2000


class _TimingOutPlaywright(_FakePlaywright):
    """A page whose every call Playwright stops at its timeout."""

    def __getattr__(self, name: str):
        async def call(**kwargs: object) -> None:
            del kwargs
            raise PlaywrightTimeoutError("Page.goto: Timeout 1000ms exceeded.")

        return call


@pytest.mark.asyncio
async def test_a_playwright_timeout_in_the_step_names_the_durable_call() -> None:
    """BROWSER-PW-005-AN-IN-STEP-TIMEOUT-SAYS-WHAT-DID-NOT-HAPPEN, for a page call."""
    goto = _member("goto")
    deadline = LocalDeadline(anyio.current_time() + 60.0)

    with pytest.raises(BrowserCallNotFinished) as refused:
        await call_member(
            _TimingOutPlaywright(),
            goto,
            chain=None,
            arguments={"url": "http://a.test/"},
            deadline=deadline,
        )

    assert durable_counterpart(goto) in str(refused.value)
    assert isinstance(refused.value.__cause__, PlaywrightTimeoutError)


@pytest.mark.asyncio
async def test_a_navigation_default_never_outlives_the_in_step_bound() -> None:
    granted = await _timeout_of(
        "goto", {"url": "http://a.test/"}, remaining_seconds=RESERVE_SECONDS + 7
    )

    assert granted == _ACTION_CAP_MS


@pytest.mark.asyncio
async def test_a_step_nearly_out_of_time_grants_what_it_has_left() -> None:
    """BROWSER-SETTLE-004: Playwright gets the remainder, not the class."""
    granted = await _timeout_of(
        "goto", {"url": "http://a.test/"}, remaining_seconds=RESERVE_SECONDS + 2
    )

    assert isinstance(granted, int)
    assert 1000 <= granted <= 2000


class _NeverAnsweringPlaywright(_FakePlaywright):
    """A page whose calls Playwright never answers."""

    def __getattr__(self, name: str):
        async def call(**kwargs: object) -> None:
            del kwargs
            await asyncio.Event().wait()

        return call


@pytest.mark.asyncio
async def test_a_wait_start_checks_its_condition_within_what_the_step_allows() -> None:
    """BROWSER-SETTLE-004: the check yields to a Step that is nearly out of time."""
    class_seconds = SyscallCeiling.SETTLE.seconds
    assert class_seconds is not None
    deadline = LocalDeadline(anyio.current_time() + RESERVE_SECONDS + MIN_SECONDS)

    held = await asyncio.wait_for(
        condition_held_at_start(
            _NeverAnsweringPlaywright(),
            _locator_member("wait_for"),
            chain=_ONE_LOCATOR,
            arguments={},
            deadline=deadline,
        ),
        timeout=class_seconds / 2,
    )

    assert held is False


# -- Every live-object result has a summary, and only those do.


def test_every_summarized_member_has_a_summary_and_every_summary_a_member() -> None:
    """Difference (2): the adapted results are exactly the ones with a summarizer."""
    adapted = {
        member.name
        for member in (*LOCATOR_MEMBERS, *PAGE_MEMBERS)
        if member.adapter is ResultAdapter.SUMMARY
    }

    assert adapted == SUMMARIZED_MEMBERS
