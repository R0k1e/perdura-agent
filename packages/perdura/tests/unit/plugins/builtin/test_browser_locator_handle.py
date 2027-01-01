"""What the sandbox does with an Agent's Locator calls before the Host is reached.

Scenarios BROWSER-CHAIN-001 (construction makes no syscall), -004 (a locator of
another scope is refused before any Host call, a regex crosses as data),
-006 (an argument that does not bind is refused before the call with the
member's parameter list) and the identity half of -009: two equal calls give one
canonical identity, so a restored handle is the handle that was bound.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.plugins.builtin.browser.browser import PageHandle
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitHandle
from perdura.plugins.builtin.browser.locator_chain import (
    MAX_CHAIN_STEPS,
    MAX_NESTING,
    MAX_STRING_CHARS,
    LocatorChain,
    RegexValue,
)
from perdura.plugins.builtin.browser.locator_handle import LocatorHandle
from perdura.plugins.builtin.browser.locator_members import bind_member_arguments
from perdura.plugins.builtin.browser.locator_surface import LOCATOR_MEMBERS
from pydantic import ValidationError


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)


def _page(page_id: str = "page-1") -> PageHandle:
    return PageHandle(browser_id="browser-1", page_id=page_id)


def _context(reply: object = None) -> MagicMock:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value=reply)
    set_sandbox_ctx(ctx)
    return ctx


def _steps(handle: LocatorHandle) -> list[dict[str, object]]:
    return LocatorChain.model_validate_json(handle.chain).model_dump(mode="json")[
        "steps"
    ]


def test_building_a_chain_makes_no_syscall() -> None:
    _context()

    built = (
        _page()
        .get_by_role("button", name="Go")
        .nth(0)
        .filter(has_text="x")
        .locator("span")
        .describe("the go button")
    )

    assert isinstance(built, LocatorHandle)
    assert [step["method"] for step in _steps(built)] == [
        "get_by_role",
        "nth",
        "filter",
        "locator",
        "describe",
    ]


def test_equal_calls_give_equal_identity_however_they_are_spelled() -> None:
    by_position = _page().get_by_role("button", name="Go", exact=None)
    by_name = _page().get_by_role(name="Go", role="button")

    assert by_position.chain == by_name.chain
    assert by_position == by_name
    assert by_position.identity_data() == by_name.identity_data()


def test_a_regex_is_recorded_as_pattern_and_flags_not_as_an_object() -> None:
    pattern = re.compile("Go|Start", re.IGNORECASE)

    built = _page().get_by_role("button", name=pattern)

    (step,) = _steps(built)
    assert step["kwargs"] == {
        "role": "button",
        "name": RegexValue(pattern="Go|Start", flags=pattern.flags).model_dump(
            mode="json"
        ),
    }


@pytest.mark.asyncio
async def test_a_locator_argument_crosses_as_a_chain_of_the_same_page() -> None:
    ctx = _context({"value": 2})
    page = _page()

    counted = await (
        page.get_by_role("listitem").filter(has=page.get_by_text("Yoga")).count()
    )

    assert counted == 2
    (operation, payload), _ = ctx.sys_call.call_args
    assert operation == "browser.locator.count"
    outer, filtered = payload["chain"]["steps"]
    assert outer["method"] == "get_by_role"
    nested = filtered["kwargs"]["has"]
    assert nested["kind"] == "chain"
    assert [step["method"] for step in nested["steps"]] == ["get_by_text"]


def test_a_locator_of_another_page_is_refused_before_any_host_call() -> None:
    _context()
    page = _page()

    with pytest.raises(ValueError, match="same page"):
        page.get_by_role("listitem").filter(has=_page("page-2").get_by_text("Yoga"))
    with pytest.raises(ValueError, match="same page"):
        page.get_by_role("listitem").and_(_page("page-3").locator("a"))


@pytest.mark.asyncio
async def test_an_argument_that_does_not_bind_is_refused_with_the_parameter_list() -> (
    None
):
    """The sandbox refuses what it cannot name; the Host binds the rest."""
    ctx = _context({"value": None})
    button = _page().get_by_role("button", name="Go")

    with pytest.raises(TypeError, match="takes 0 positional arguments"):
        await button.click("positional")
    ctx.sys_call.assert_not_called()

    await button.click(nonexistent_option=1)
    (_, payload), _ = ctx.sys_call.call_args
    click = next(member for member in LOCATOR_MEMBERS if member.name == "click")
    with pytest.raises(TypeError) as refused:
        bind_member_arguments(click, (), dict(payload["arguments"]))

    assert "nonexistent_option" in str(refused.value)
    assert "click takes (" in str(refused.value)
    assert "modifiers" in str(refused.value)


def test_an_object_that_cannot_cross_is_refused_by_type() -> None:
    page = _page()

    with pytest.raises(TypeError, match="cannot be sent to the browser"):
        page.get_by_text(object())
    with pytest.raises(TypeError, match="string keys"):
        page.locator("a").filter(has_text={1: "x"})


@pytest.mark.asyncio
async def test_fill_sends_the_reference_text_and_not_plaintext() -> None:
    ctx = _context({"value": None})
    ref = OpaqueSecretRef(name="api_token")

    await _page().get_by_label("Token").fill(ref)

    (operation, payload), _ = ctx.sys_call.call_args
    assert operation == "browser.locator.fill"
    assert payload["arguments"]["value"] == "${perdura.secret:api_token}"


def test_a_chain_is_bounded_in_steps_string_size_and_nesting() -> None:
    page = _page()
    chain = page.get_by_role("list")
    for _ in range(MAX_CHAIN_STEPS - 1):
        chain = chain.nth(0)
    assert len(_steps(chain)) == MAX_CHAIN_STEPS

    with pytest.raises(ValueError):
        chain.nth(0)
    with pytest.raises(ValueError, match=str(MAX_STRING_CHARS)):
        page.get_by_text("x" * (MAX_STRING_CHARS + 1))

    nested = page.get_by_text("leaf")
    for _ in range(MAX_NESTING):
        nested = page.locator("a").filter(has=nested)
    with pytest.raises(ValueError, match="levels deep"):
        page.locator("a").filter(has=nested)


@pytest.mark.asyncio
async def test_a_script_that_reads_the_dom_reaches_the_host_and_returns_its_value() -> (
    None
):
    _context({"value": "<button>Go</button>"})
    button = _page().get_by_role("button")

    read = await button.evaluate("(el) => el.outerHTML")

    assert read == "<button>Go</button>"


@pytest.mark.asyncio
async def test_an_async_browser_wait_answer_becomes_a_durable_handle() -> None:
    _context(
        {
            "value": {
                "operation_id": "handle:browser:job-1:wait-1",
                "wait_id": "wait-1",
                "browser_id": "browser-1",
                "page_id": "page-1",
                "wait_kind": "locator_state",
                "event": "",
                "wait_state": "visible",
            }
        }
    )

    waited = await _page().locator("#late").wait_for(state="visible").handle()

    assert isinstance(waited, BrowserWaitHandle)
    assert waited.operation_id == "handle:browser:job-1:wait-1"
    assert waited.wait_id == "wait-1"


@pytest.mark.asyncio
async def test_an_answer_the_host_marks_too_large_raises_naming_size_and_remedy() -> (
    None
):
    _context({"too_large": 60_002})

    with pytest.raises(ValueError) as refused:
        await _page().locator("#big").text_content()

    message = str(refused.value)
    assert "60002" in message
    assert "50000" in message
    assert "count()" in message


@pytest.mark.asyncio
async def test_all_answers_with_handles_the_agent_can_read_through() -> None:
    _context({"value": 3})

    handles = await _page().get_by_role("listitem").all()

    assert [[step["method"] for step in _steps(handle)] for handle in handles] == [
        ["get_by_role", "nth"]
    ] * 3
    assert [_steps(handle)[-1]["kwargs"] for handle in handles] == [
        {"index": 0},
        {"index": 1},
        {"index": 2},
    ]


def _settled(value: object) -> dict[str, object]:
    return {"kind": "succeeded", "result": {"value": value}}


def _wait_handle() -> BrowserWaitHandle:
    return BrowserWaitHandle(
        operation_id="handle:browser:job-1:wait-1",
        wait_id="wait-1",
        wait_kind="page_event",
    )


@pytest.mark.asyncio
async def test_a_browser_wait_result_always_carries_value_and_held_at_start() -> None:
    settled = {"wait_kind": "page_event", "value": None, "held_at_start": None}
    _context(_settled(settled))

    result = await _wait_handle()

    assert result == settled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "committed",
    [
        {"wait_kind": "page_event", "event": "load"},
        # PERSISTED-SHAPES-MIGRATE-OR-INVALIDATE: a wait settled before
        # held_at_start existed no longer reads by awaiting it.
        {"wait_kind": "page_event", "value": None},
    ],
)
async def test_a_browser_wait_result_of_another_shape_is_refused(
    committed: dict[str, object],
) -> None:
    _context(_settled(committed))

    with pytest.raises(ValidationError):
        await _wait_handle()
