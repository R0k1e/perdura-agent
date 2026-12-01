"""What a browser navigation, close and screenshot declare and hand back.

A navigation answers Playwright's own return as plain data; a close answers
the control status; a screenshot offers Playwright's `path`, which the Task's
own process writes and the Host never receives.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass

import pytest
from helpers.actor_deadline import actor_test_deadline
from perdura.abi.tool.control_status import CONTROL_STATUS_SHAPE
from perdura.abi.tool.definition import ToolReturnKind
from perdura.abi.tool.specification import DEFERRED_MUTATING_NONE, ToolGist
from perdura.plugins.builtin.browser.browser import BrowserSession, PageHandle
from perdura.plugins.builtin.browser.browser_summaries import (
    NAVIGATION_RESPONSE_FIELDS,
    NAVIGATION_RESPONSE_RETURNS,
)
from perdura.plugins.builtin.browser.locator_classification import (
    LOCATOR_CLASSIFICATION,
)
from perdura.plugins.builtin.browser.locator_handle import (
    SCREENSHOT_IMAGE_TYPES,
    SCREENSHOT_SUFFIX_TYPES,
)
from perdura.plugins.builtin.browser.locator_members import (
    SAVE_PATH_PARAMETER,
    LocatorMemberKind,
    ResultAdapter,
)
from perdura.plugins.builtin.browser.locator_replay import call_member, encode_result
from perdura.plugins.builtin.browser.locator_surface_generated import (
    LOCATOR_MEMBERS,
    PAGE_MEMBERS,
    SESSION_MEMBERS,
)
from perdura.plugins.builtin.browser.page_classification import PAGE_CLASSIFICATION
from playwright._impl._element_handle import determine_screenshot_type
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Response


def test_a_navigation_declares_playwrights_response_facts_or_none() -> None:
    """Each navigation answers the Response's own facts, and may answer None."""
    navigations = {
        member.name: member
        for member in PAGE_MEMBERS
        if member.kind is LocatorMemberKind.NAVIGATION
    }

    assert set(navigations) == {"goto", "reload", "go_back", "go_forward"}
    for member in navigations.values():
        assert member.adapter is ResultAdapter.RESPONSE
        assert member.returns == NAVIGATION_RESPONSE_RETURNS
        assert f"PageHandle.{member.name}" not in DEFERRED_MUTATING_NONE
    for name in NAVIGATION_RESPONSE_FIELDS:
        assert isinstance(inspect.getattr_static(Response, name), property), name


@dataclass(frozen=True)
class _AnsweredNavigation:
    """What a Response exposes, with facts the Agent is not handed."""

    url: str
    status: int
    status_text: str
    ok: bool
    headers: dict[str, str]


def test_a_navigation_answer_is_the_responses_named_facts_or_none() -> None:
    goto = next(member for member in PAGE_MEMBERS if member.name == "goto")
    answered = _AnsweredNavigation(
        url="http://fixture.test/missing",
        status=404,
        status_text="Not Found",
        ok=False,
        headers={"set-cookie": "session=1"},
    )

    assert encode_result(goto, None) == {"value": None}
    assert encode_result(goto, answered) == {
        "value": {
            "url": "http://fixture.test/missing",
            "status": 404,
            "status_text": "Not Found",
            "ok": False,
        }
    }


def test_a_close_declares_the_control_status_and_leaves_the_deferral_list() -> None:
    for handle, members in (
        (PageHandle, PAGE_MEMBERS),
        (BrowserSession, SESSION_MEMBERS),
    ):
        close = next(m for m in members if m.name == "close")
        declared = next(m for m in handle.contract.methods if m.name == "close")

        assert close.adapter is ResultAdapter.CONTROL_STATUS
        assert close.returns == CONTROL_STATUS_SHAPE.name
        assert declared.return_kind is ToolReturnKind.VALUE
        assert declared.gist is ToolGist.VALUE
        assert f"{handle.contract.handle_type}.close" not in DEFERRED_MUTATING_NONE


def test_a_screenshot_offers_playwrights_path_and_returns_a_path() -> None:
    """Every Playwright screenshot parameter but the in-Step timeout is offered."""
    for members, rows, playwright_screenshot in (
        (PAGE_MEMBERS, PAGE_CLASSIFICATION, Page.screenshot),
        (LOCATOR_MEMBERS, LOCATOR_CLASSIFICATION, Locator.screenshot),
    ):
        member = next(m for m in members if m.name == "screenshot")
        row = next(r for r in rows if r.name == "screenshot")
        offered = {p.name for p in member.parameters}
        playwright = set(inspect.signature(playwright_screenshot).parameters)

        assert row.withheld == ()
        assert offered == playwright - {"self", "timeout"}
        assert SAVE_PATH_PARAMETER in offered
        assert member.adapter is ResultAdapter.SAVED_FILE
        assert member.returns == "str"


def test_a_save_paths_suffix_names_the_type_playwright_takes_from_it() -> None:
    for suffix, image_type in SCREENSHOT_SUFFIX_TYPES.items():
        assert determine_screenshot_type(f"shot{suffix}") == image_type
        assert image_type in SCREENSHOT_IMAGE_TYPES
    with pytest.raises(PlaywrightError):
        determine_screenshot_type("shot.gif")
    assert set(SCREENSHOT_SUFFIX_TYPES) == {".png", ".jpg", ".jpeg", ".webp"}


@pytest.mark.anyio
async def test_the_host_saves_nothing_at_a_path_it_is_given() -> None:
    """A save path that reaches the Host is refused before Playwright is called."""
    for members in (PAGE_MEMBERS, LOCATOR_MEMBERS):
        screenshot = next(m for m in members if m.name == "screenshot")
        with pytest.raises(ValueError):
            await call_member(
                object(),
                screenshot,
                chain=None,
                arguments={SAVE_PATH_PARAMETER: "/tmp/host-side.png"},
                deadline=actor_test_deadline(),
            )
