"""A page that showed a refused document serves no call, whatever its close does.

Chromium can drop a page close sent while the page commits a navigation, and
Playwright then waits for that close without a limit. These tests hold the close
of a real page, so that state exists on every run.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from functools import wraps
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_implementations
from helpers.network_object_admission import endpoint_authority
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_permission_enforcement import registration_of
from loguru import logger
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import OperationOutcome, OperationOutcomeUnknown
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
)
from perdura.plugins.builtin.browser import driver as browser_driver
from perdura.plugins.builtin.browser.driver import BrowserDriver, BrowserResource
from perdura.plugins.builtin.browser.navigation_policy import BrowserNavigationDenied
from playwright.async_api import Page

if TYPE_CHECKING:
    from loguru import Message

_REFUSED_TITLE = "refused document"
_BLOB = (
    f"URL.createObjectURL(new Blob(['<title>{_REFUSED_TITLE}</title>'], "
    "{type: 'text/html'}))"
)
_SELF_NAVIGATION = f"() => new Promise(() => {{ window.location.href = {_BLOB}; }})"
_POPUP = f"() => new Promise(() => {{ window.open({_BLOB}); }})"
# A held close ends at any figure; the product's own figure only adds waiting.
_CLOSE_BOUND_MS = 200


class _Operations(UnexpectedRunOwnedOperations):
    def __init__(self) -> None:
        self.completions: list[HandleCompletion] = []
        self.finished = asyncio.Event()

    async def submit_handle_operation(self, submission: object) -> None:
        del submission

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)
        self.finished.set()


@dataclass(frozen=True)
class _Session:
    driver: BrowserDriver
    context: MagicMock
    resource: BrowserResource
    page_id: str
    live: Page

    async def call(self, member: str, **arguments: object) -> object:
        answer = await registration_of(
            self.driver.ops(), f"browser.page.{member}"
        ).provider(
            {
                "browser_id": self.resource.browser_id,
                "page_id": self.page_id,
                "arguments": arguments,
            },
            self.context,
        )
        assert isinstance(answer, dict)
        return answer["value"]


@pytest.fixture
def held_close(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Every page close starts and never ends; the event states that one began."""

    started = asyncio.Event()

    # The Plugin reads the signatures of the Playwright members it offers.
    @wraps(Page.close)
    async def close(_page: Page, **_options: object) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Page, "close", close)
    return started


@asynccontextmanager
async def _session() -> AsyncIterator[_Session]:
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = "context-browser-refused-page"
    context.run_id = "run-browser-refused-page"
    context.deadline = actor_test_deadline()
    context.network_egress = endpoint_authority(rules=())
    context.run_owned_operations = _Operations()
    driver = BrowserDriver(implementations=builtin_implementations("tool-browser"))
    await driver.open_context(context.context_id)
    created = await driver.browser_create({}, context)
    resource = await driver.open({"connect_id": str(created["browser_id"])}, context)
    assert isinstance(resource, BrowserResource)
    try:
        opened = await driver.browser_new_page(created, context)
        page_id = str(opened["value"])
        yield _Session(driver, context, resource, page_id, resource.page(page_id))
    finally:
        await resource.close()
        await driver.shutdown()


@contextmanager
def _warned_pages() -> Iterator[list[object]]:
    """The page each warning about an unfinished page close names."""

    named: list[object] = []

    def record(message: Message) -> None:
        extra = message.record["extra"]
        if "page_id" in extra:
            named.append(extra["page_id"])

    sink = logger.add(record, level="WARNING")
    try:
        yield named
    finally:
        logger.remove(sink)


async def _session_ended(resource: BrowserResource) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not resource.closed:
            await asyncio.sleep(0.01)
        # The first close holds the session until its release has finished.
        await resource.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expression", [_SELF_NAVIGATION, _POPUP], ids=["self", "popup"]
)
async def test_a_refused_page_answers_every_call_with_the_refusal(
    held_close: asyncio.Event, expression: str
) -> None:
    async with _session() as session:
        with pytest.raises(BrowserNavigationDenied):
            await session.call("evaluate", expression=expression)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await held_close.wait()
        assert not session.live.is_closed()

        for member, arguments in (
            ("title", {}),
            ("content", {}),
            ("evaluate", {"expression": "document.title"}),
            ("wait_for_function", {"expression": "document.title"}),
            ("title", {}),
        ):
            with pytest.raises(BrowserNavigationDenied):
                await session.call(member, **arguments)
        with pytest.raises(BrowserNavigationDenied):
            session.resource.page(session.page_id)
        assert not session.resource.closed


@pytest.mark.asyncio
async def test_a_call_queued_behind_the_refused_one_is_refused(
    held_close: asyncio.Event,
) -> None:
    async with _session() as session:
        first = asyncio.create_task(
            session.call("evaluate", expression=_SELF_NAVIGATION)
        )
        lock = session.resource.page_lock(session.page_id)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not lock.locked() and not first.done():
                await asyncio.sleep(0)
        queued = asyncio.create_task(session.call("title"))
        outcomes = await asyncio.gather(first, queued, return_exceptions=True)

    assert [type(outcome) for outcome in outcomes] == [BrowserNavigationDenied] * 2


@pytest.mark.asyncio
async def test_a_running_wait_does_not_read_the_refused_document(
    held_close: asyncio.Event,
) -> None:
    async with _session() as session:
        operations = session.context.run_owned_operations
        await session.call(
            "wait_for_function",
            expression=f"document.title === {_REFUSED_TITLE!r}",
            # product-budget: 0 is how a caller of Playwright asks for no limit.
            timeout=0,
        )
        with pytest.raises(BrowserNavigationDenied):
            await session.call("evaluate", expression=_SELF_NAVIGATION)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await operations.finished.wait()

    (completion,) = operations.completions
    assert isinstance(completion, HandleCompletionWithError)
    assert completion.status is OperationOutcome.FAILED


@pytest.mark.asyncio
async def test_a_refused_page_that_does_not_close_ends_its_session(
    held_close: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_driver, "CLOSE_BOUND_MS", _CLOSE_BOUND_MS)
    async with _session() as session:
        with _warned_pages() as warned:
            with pytest.raises(BrowserNavigationDenied):
                await session.call("evaluate", expression=_SELF_NAVIGATION)
            await _session_ended(session.resource)

        assert warned == [session.page_id]
        assert session.live.is_closed()
        assert not session.driver.holds(
            {"browser_id": session.resource.browser_id},
            context_id=session.context.context_id,
        )


@pytest.mark.asyncio
async def test_an_unknown_outcome_is_told_when_the_page_does_not_close(
    held_close: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_driver, "CLOSE_BOUND_MS", _CLOSE_BOUND_MS)
    async with _session() as session:
        session.context.run_id = None
        session.context.settings = SimpleNamespace(operation_timeout=0.5)
        with pytest.raises(OperationOutcomeUnknown):
            await session.call("evaluate", expression="() => new Promise(() => {})")

        assert session.live.is_closed()
        assert session.resource.closed


pytestmark = [pytest.mark.contract_family("runtime.browser")]
