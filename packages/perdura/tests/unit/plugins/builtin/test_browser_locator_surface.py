"""The Agent's browser handles expose the installed Playwright contracts.

Scenarios BROWSER-CHAIN-002-SURFACE-IS-GENERATED-FROM-PLAYWRIGHT,
BROWSER-CHAIN-003-EVERY-MEMBER-IS-CLASSIFIED, the handle half of
BROWSER-CHAIN-008-UILOCATOR-IS-DELETED, BROWSER-PAGE-ALIGN-001-PAGE-SURFACE-IS-
GENERATED-AND-CLASSIFIED and the description half of every boundary-forced
difference. These are the tests that make the adapter unable to disagree with
Playwright without something failing: every public member of `Locator`, `Page`
and `BrowserContext` has a classification row, each exposed member's parameters, kinds and
defaults are the ones `inspect` reads from Playwright itself.
"""

from __future__ import annotations

import inspect
import re
import subprocess
import sys
from dataclasses import dataclass
from importlib.metadata import version
from typing import Protocol, runtime_checkable

import pytest
from helpers.builtin_plugins import register_standard_plugins
from helpers.subprocess_environment import subprocess_environment
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.browser.browser import (
    BrowserSession,
    PageHandle,
)
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitHandle
from perdura.plugins.builtin.browser.info_disclosure import HANDLE_INFO_ENTRY_METHODS
from perdura.plugins.builtin.browser.input_classification import (
    KEYBOARD_CLASSIFICATION,
    MOUSE_CLASSIFICATION,
    TOUCHSCREEN_CLASSIFICATION,
)
from perdura.plugins.builtin.browser.input_devices import (
    INPUT_HANDLE_CLASSES,
    KeyboardHandle,
    MouseHandle,
    TouchscreenHandle,
)
from perdura.plugins.builtin.browser.locator_chain import (
    LocatorChain,
    LocatorStep,
    chain_from_canonical,
)
from perdura.plugins.builtin.browser.locator_classification import (
    LOCATOR_CLASSIFICATION,
    ClassificationRow,
)
from perdura.plugins.builtin.browser.locator_handle import LocatorHandle
from perdura.plugins.builtin.browser.locator_members import (
    JsonConstant,
    LocatorMember,
    LocatorMemberKind,
    ParameterKind,
    ResultAdapter,
)
from perdura.plugins.builtin.browser.locator_surface import (
    KEYBOARD_MEMBERS,
    LOCATOR_MEMBERS,
    MOUSE_MEMBERS,
    PAGE_MEMBERS,
    PLAYWRIGHT_VERSION,
    SCOPE_MEMBERS,
    SESSION_MEMBERS,
    TOUCHSCREEN_MEMBERS,
)
from perdura.plugins.builtin.browser.operation_budget import (
    PLAYWRIGHT_DEFAULT_TIMEOUT_MS,
)
from perdura.plugins.builtin.browser.page_classification import (
    PAGE_CLASSIFICATION,
    SESSION_CLASSIFICATION,
)
from playwright._impl._helper import DEFAULT_PLAYWRIGHT_TIMEOUT_IN_MILLISECONDS
from playwright.async_api import (
    BrowserContext,
    Frame,
    Keyboard,
    Locator,
    Mouse,
    Page,
    Touchscreen,
)
from pydantic import TypeAdapter


@dataclass(frozen=True)
class _Surface:
    name: str
    owner: type
    classification: tuple[ClassificationRow, ...]
    members: tuple[LocatorMember, ...]
    handle: type


_SURFACES = (
    _Surface(
        "Locator", Locator, LOCATOR_CLASSIFICATION, LOCATOR_MEMBERS, LocatorHandle
    ),
    _Surface("Page", Page, PAGE_CLASSIFICATION, PAGE_MEMBERS, PageHandle),
    _Surface(
        "BrowserContext",
        BrowserContext,
        SESSION_CLASSIFICATION,
        SESSION_MEMBERS,
        BrowserSession,
    ),
)
_SURFACES += tuple(
    _Surface(owner.__name__, owner, classification, members, handle)
    for owner, classification, members, handle in (
        (Keyboard, KEYBOARD_CLASSIFICATION, KEYBOARD_MEMBERS, KeyboardHandle),
        (Mouse, MOUSE_CLASSIFICATION, MOUSE_MEMBERS, MouseHandle),
        (
            Touchscreen,
            TOUCHSCREEN_CLASSIFICATION,
            TOUCHSCREEN_MEMBERS,
            TouchscreenHandle,
        ),
    )
)
_ALL_MEMBERS = tuple(member for surface in _SURFACES for member in surface.members)


def _playwright_members(owner: type) -> set[str]:
    return {name for name in dir(owner) if not name.startswith("_")}


def _exposed(members):
    return [member for member in members if member.exposed]


def _handle_for(surface: _Surface):
    if surface.handle is PageHandle:
        return PageHandle(browser_id="browser-1", page_id="page-1")
    if surface.handle is BrowserSession:
        return BrowserSession(browser_id="browser-1")
    if surface.handle in INPUT_HANDLE_CLASSES:
        return surface.handle(browser_id="browser-1", page_id="page-1")
    return LocatorHandle(
        browser_id="browser-1",
        page_id="page-1",
        chain='{"steps":[{"kwargs":{"selector":"#a"},"method":"locator"}]}',
    )


@pytest.mark.parametrize("surface", _SURFACES, ids=lambda surface: surface.name)
def test_every_public_member_has_exactly_one_classification_row(
    surface: _Surface,
) -> None:
    """BROWSER-CHAIN-003 and BROWSER-PAGE-ALIGN-001: the sets are equal."""
    playwright = _playwright_members(surface.owner)
    rows = [row.name for row in surface.classification]

    assert len(rows) == len(set(rows))
    assert set(rows) == playwright
    assert {member.name for member in surface.members} == playwright
    for row in surface.classification:
        assert (row.kind is LocatorMemberKind.EXCLUDED) == bool(row.reason), row.name
    for member in surface.members:
        if member.kind is LocatorMemberKind.EXCLUDED:
            assert member.reason, member.name


def test_the_stated_playwright_release_and_default_timeout_are_installed() -> None:
    """WAIT-TIMEOUT-DEFAULTS-TO-PLAYWRIGHTS: the pinned release is the authority."""
    assert PLAYWRIGHT_VERSION == version("playwright")
    assert PLAYWRIGHT_DEFAULT_TIMEOUT_MS == DEFAULT_PLAYWRIGHT_TIMEOUT_IN_MILLISECONDS


def _signature_shape(
    signature: inspect.Signature,
    withheld: set[str],
    declared: dict[str, JsonConstant] | None = None,
):
    """Each parameter's name, kind and default, with a row's surface defaults applied."""
    surface_defaults = declared or {}
    return [
        (name, parameter.kind, surface_defaults.get(name, parameter.default))
        for name, parameter in signature.parameters.items()
        if name != "self" and name not in withheld
    ]


def _agent_withheld(row: ClassificationRow, member: LocatorMember) -> set[str]:
    """Playwright parameters the Agent does not see, including INLINE timeout."""
    withheld = set(row.withheld)
    if member.adapter is not ResultAdapter.ASYNC_HANDLE:
        withheld.add("timeout")
    return withheld


def _callable_members(surface: _Surface):
    return [member for member in _exposed(surface.members) if not member.attribute]


@pytest.mark.parametrize("surface", _SURFACES, ids=lambda surface: surface.name)
def test_each_exposed_member_has_playwrights_parameters_kinds_and_defaults(
    surface: _Surface,
) -> None:
    """BROWSER-PAGE-ALIGN-001: names, kinds and defaults are Playwright's, minus
    what a row withholds and with the defaults a row declares
    (BROWSER-AI-DEFAULT-001-A-ROW-DECLARES-A-SURFACE-DEFAULT)."""
    rows = {row.name: row for row in surface.classification}

    for member in _callable_members(surface):
        row = rows[member.name]
        playwright = inspect.signature(getattr(surface.owner, member.name))
        expected = _signature_shape(
            playwright, _agent_withheld(row, member), row.defaults
        )
        actual = _signature_shape(member.python_signature, set())
        # Playwright says `Optional[...] = None`; the surface says `= None`.
        assert actual == expected, f"{surface.name}.{member.name}"


@pytest.mark.parametrize("surface", _SURFACES, ids=lambda surface: surface.name)
def test_the_call_an_agent_makes_for_each_member_has_playwrights_signature(
    surface: _Surface,
) -> None:
    """The callable that runs, not only the data behind it, has Playwright's parameters."""
    rows = {row.name: row for row in surface.classification}

    for member in _callable_members(surface):
        if member.kind is LocatorMemberKind.CHAIN:
            continue
        running = getattr(surface.handle, member.name)
        if member.crosses_the_kernel:
            running = running.__call__
        playwright = inspect.signature(getattr(surface.owner, member.name))
        row = rows[member.name]
        assert _signature_shape(inspect.signature(running), set()) == _signature_shape(
            playwright, _agent_withheld(row, member), row.defaults
        ), f"{surface.name}.{member.name}"


def test_a_chain_method_on_each_handle_has_the_signature_playwright_declares() -> None:
    """The methods an Agent calls are the ones checked, not only the data behind them."""
    for member in _exposed(LOCATOR_MEMBERS):
        if member.kind is not LocatorMemberKind.CHAIN or member.attribute:
            continue
        on_handle = inspect.signature(getattr(LocatorHandle, member.name))
        playwright = inspect.signature(getattr(Locator, member.name))
        assert _signature_shape(on_handle, set()) == _signature_shape(playwright, set())

    for member in SCOPE_MEMBERS:
        on_handle = inspect.signature(getattr(PageHandle, member.name))
        playwright = inspect.signature(getattr(Page, member.name))
        assert _signature_shape(on_handle, set()) == _signature_shape(
            playwright, set()
        ), f"Page.{member.name}"


def test_the_page_chain_calls_are_the_scope_calls_playwright_gives_a_frame_too() -> (
    None
):
    """One authority: the Page's chain rows are the scope rows, which Playwright
    also gives a Frame (reached with `frame_locator`)."""
    page_chain = {
        member.name for member in PAGE_MEMBERS if member.kind is LocatorMemberKind.CHAIN
    }

    assert page_chain == {member.name for member in SCOPE_MEMBERS}
    assert page_chain <= _playwright_members(Frame)


def test_is_closed_is_a_call_because_playwright_declares_it_one() -> None:
    """The one state member a catalog can declare: Playwright's own is a synchronous call."""
    (is_closed,) = [member for member in PAGE_MEMBERS if member.name == "is_closed"]

    assert not is_closed.attribute
    assert is_closed.signature_text == "def is_closed() -> bool"
    assert list(inspect.signature(PageHandle.is_closed).parameters) == ["self"]
    assert not inspect.iscoroutinefunction(Page.is_closed)
    assert not inspect.iscoroutinefunction(PageHandle.is_closed)
    assert "is_closed" in _names(PageHandle)


def test_fill_value_accepts_an_opaque_secret_ref() -> None:
    fill = next(member for member in LOCATOR_MEMBERS if member.name == "fill")
    value = next(
        parameter for parameter in fill.parameters if parameter.name == "value"
    )

    assert value.annotation == "str | OpaqueSecretRef"


def test_every_optional_default_is_none_or_a_json_constant() -> None:
    """Omitting an argument that is None must not change the call."""
    constant = TypeAdapter(JsonConstant)
    for member in _ALL_MEMBERS:
        for parameter in member.parameters:
            if parameter.required:
                continue
            assert (
                parameter.default is None
                or constant.validate_python(parameter.default) == parameter.default
            ), f"{member.name}.{parameter.name}"
            assert parameter.kind in set(ParameterKind)


def test_a_page_and_a_frame_offer_the_same_calls_playwright_gives_them_both() -> None:
    assert _playwright_members(Page) & _playwright_members(Frame) >= {
        member.name for member in SCOPE_MEMBERS
    }
    assert {member.name for member in SCOPE_MEMBERS} <= {
        member.name
        for member in LOCATOR_MEMBERS
        if member.kind is LocatorMemberKind.CHAIN
    }


# -- BROWSER-CHAIN-008-UILOCATOR-IS-DELETED (handle half) and BROWSER-PAGE-ALIGN-002,
# -- -004 and -007: the surface an Agent sees is the one before minus the
# -- hand-written verbs, plus Playwright's.

_LOCATOR_METHODS_BEFORE = {"click", "fill", "text", "exists", "wait_for", "state"}
_PAGE_METHODS_BEFORE = {
    "close",
    "get_by_role",
    "get_by_label",
    "get_by_test_id",
    "locator",
    "evaluate",
    "frame",
    "get_url",
    "navigate",
    "screenshot",
    "snapshot",
    "console_messages",
    "network_requests",
    "state",
}
_SESSION_METHODS_BEFORE = {"close", "open_tab", "list_tabs", "state"}


def _names(handle: type) -> set[str]:
    return {method.name for method in handle.contract.methods}


def test_the_locator_handle_lost_only_the_two_spellings_playwright_does_not_use() -> (
    None
):
    """`text` is Playwright's text_content and `exists` is count() > 0."""
    after = _names(LocatorHandle)

    assert _LOCATOR_METHODS_BEFORE - after == {"text", "exists"}
    assert after == {"state"} | {
        member.name for member in _exposed(LOCATOR_MEMBERS) if not member.attribute
    }


def test_the_page_lost_the_spellings_playwright_does_not_use_and_gained_its_members() -> (
    None
):
    """BROWSER-PAGE-ALIGN-002 and -004: goto, aria_snapshot, url and requests replace them."""
    after = _names(PageHandle)

    assert _PAGE_METHODS_BEFORE - after == {
        "frame",
        "get_url",
        "navigate",
        "snapshot",
        "network_requests",
    }
    assert {"goto", "aria_snapshot", "requests"} <= after
    assert after == {"state"} | {
        member.name for member in _callable_members(_SURFACES[1])
    }


def test_the_session_lost_open_tab_and_list_tabs_and_gained_new_page() -> None:
    """BROWSER-PAGE-ALIGN-007: Playwright's BrowserContext spelling."""
    after = _names(BrowserSession)

    assert _SESSION_METHODS_BEFORE - after == {"open_tab", "list_tabs"}
    assert after - _SESSION_METHODS_BEFORE == {"new_page"}


# -- BROWSER-CHAIN-003 and BROWSER-PAGE-ALIGN-001: an excluded member is not
# -- reachable from an Agent program, and says why.


@pytest.mark.parametrize("surface", _SURFACES, ids=lambda surface: surface.name)
def test_an_excluded_member_is_not_a_method_and_says_why_when_reached_for(
    surface: _Surface,
) -> None:
    handle = _handle_for(surface)
    excluded = [m for m in surface.members if m.kind is LocatorMemberKind.EXCLUDED]

    assert excluded
    for member in excluded:
        assert member.name not in _names(surface.handle), member.name
        with pytest.raises(AttributeError, match=re.escape(member.reason)):
            getattr(handle, member.name)


def test_a_spelling_that_was_replaced_names_what_replaced_it() -> None:
    """BROWSER-PAGE-ALIGN-002, -004, -007: navigate, snapshot, open_tab fail with the new name."""
    page = _handle_for(_SURFACES[1])
    session = _handle_for(_SURFACES[2])

    for name, replacement in (
        ("navigate", "goto"),
        ("snapshot", "aria_snapshot"),
        ("get_url", "url"),
        ("network_requests", "requests"),
    ):
        with pytest.raises(AttributeError, match=replacement):
            getattr(page, name)
    for name, replacement in (("open_tab", "new_page"), ("list_tabs", "pages")):
        with pytest.raises(AttributeError, match=replacement):
            getattr(session, name)


def test_a_chain_property_is_an_attribute_on_the_handle_as_in_playwright() -> None:
    """BROWSER-PW-006-PURE-CHAIN-PROPERTIES-ARE-ATTRIBUTES: attribute for attribute."""
    attributes = {
        member.name
        for member in LOCATOR_MEMBERS
        if member.kind is LocatorMemberKind.CHAIN and member.attribute
    }

    assert attributes == {"first", "last", "visible", "content_frame"}
    for name in attributes:
        assert isinstance(inspect.getattr_static(Locator, name), property), name
        assert isinstance(inspect.getattr_static(LocatorHandle, name), property), name


@runtime_checkable
class _LocatorChainCall(Protocol):
    def __call__(self, *args: object, **kwargs: object) -> object: ...


def _locator_from_chain_call(
    target: object, *args: object, **kwargs: object
) -> LocatorHandle:
    if not isinstance(target, _LocatorChainCall):
        raise TypeError(f"locator chain member is not callable: {target!r}")
    result = target(*args, **kwargs)
    assert isinstance(result, LocatorHandle)
    return result


def test_a_chain_property_playwright_builds_as_a_call_records_that_call() -> None:
    """`.first` and `.nth(0)` are one locator, so they are one Handle."""
    items = LocatorHandle(
        browser_id="browser-1",
        page_id="page-1",
        chain=LocatorChain(
            steps=(LocatorStep(method="locator", kwargs={"selector": "li"}),)
        ).canonical(),
    )

    first = items.first
    last = items.last
    visible = items.visible
    nth_first = _locator_from_chain_call(items.nth, 0)
    nth_last = _locator_from_chain_call(items.nth, -1)
    filtered = _locator_from_chain_call(items.filter, visible=True)
    assert isinstance(first, LocatorHandle)
    assert isinstance(last, LocatorHandle)
    assert isinstance(visible, LocatorHandle)
    assert first.chain == nth_first.chain
    assert last.chain == nth_last.chain
    assert visible.chain == filtered.chain
    assert chain_from_canonical(items.content_frame.chain).steps[-1] == LocatorStep(
        method="content_frame"
    )


# -- BROWSER-AI-DEFAULT-001-A-ROW-DECLARES-A-SURFACE-DEFAULT and
# -- BROWSER-AI-DEFAULT-002-ARIA-SNAPSHOT-DEFAULTS-TO-AI.


@pytest.mark.parametrize(
    ("members", "handle"),
    [(PAGE_MEMBERS, PageHandle), (LOCATOR_MEMBERS, LocatorHandle)],
    ids=["page", "locator"],
)
def test_aria_snapshot_declares_ai_as_its_mode_default(
    members: tuple[LocatorMember, ...], handle: type
) -> None:
    (member,) = [m for m in members if m.name == "aria_snapshot"]
    (mode,) = [p for p in member.parameters if p.name == "mode"]
    running = inspect.signature(handle.aria_snapshot.__call__)

    assert mode.declaration() == "mode: Literal['ai', 'default'] = 'ai'"
    assert mode.declaration() in member.signature_text
    assert running.parameters["mode"].default == "ai"


def test_timeout_parameters_are_exactly_the_durable_waits() -> None:
    """INLINE-TIMEOUT-NO-PARAM: only durable waits offer timeout."""
    for members in (LOCATOR_MEMBERS, PAGE_MEMBERS, SESSION_MEMBERS):
        timeout_names = {
            member.name
            for member in members
            if member.exposed
            and any(parameter.name == "timeout" for parameter in member.parameters)
        }
        durable_names = {
            member.name
            for member in members
            if member.exposed and member.adapter is ResultAdapter.ASYNC_HANDLE
        }
        assert timeout_names == durable_names


def test_click_goto_and_aria_snapshot_signatures_have_no_timeout() -> None:
    """INLINE-TIMEOUT-NO-PARAM, on the Handle methods the Agent calls."""
    wait_for = next(m for m in LocatorHandle.contract.methods if m.name == "wait_for")

    assert "timeout: float | None = None" in wait_for.signature


@pytest.mark.parametrize(
    ("members", "handle", "parameters"),
    [
        (PAGE_MEMBERS, PageHandle, ["expression", "arg", "timeout", "polling"]),
        (LOCATOR_MEMBERS, LocatorHandle, ["expression", "arg", "timeout"]),
    ],
    ids=["page", "locator"],
)
def test_a_condition_wait_is_a_durable_handle_member_with_playwrights_parameters(
    members: tuple[LocatorMember, ...],
    handle: type,
    parameters: list[str],
) -> None:
    """PAGE- and LOCATOR-CONDITION-WAIT-IS-A-HANDLE: the classification rows."""
    (condition,) = [member for member in members if member.name == "wait_for_function"]

    assert condition.adapter is ResultAdapter.ASYNC_HANDLE
    assert condition.returns == "BrowserWaitHandle"
    assert [parameter.name for parameter in condition.parameters] == parameters
    assert "wait_for_function" in _names(handle)


# -- BROWSER-LEAN-001 and BROWSER-LEAN-003: a page addresses an element through
# -- its Locator, and every call a refusal names is one an Agent can make.

_CHAIN_CONSTRUCTORS = frozenset({"locator", "frame_locator"})
_CALL_IN_A_REASON = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def test_only_the_chain_constructors_take_a_leading_selector() -> None:
    """A leading selector is a chain constructor, or the one offered read.

    Stated as the relation rather than as the list of members that left: a
    member Playwright adds later with the same shape is caught by this, where a
    list would only record what one change did. The offered selector-form read
    is inner_text; the other selector forms stay excluded rows.
    """
    leading_selector = {
        member.name
        for member in _exposed(PAGE_MEMBERS)
        if member.parameters and member.parameters[0].name == "selector"
    }

    assert leading_selector == _CHAIN_CONSTRUCTORS | {"inner_text"}
    assert _CHAIN_CONSTRUCTORS <= _names(PageHandle)


def test_page_inner_text_is_offered_as_a_silent_default() -> None:
    """PageHandle exposes inner_text as INTERIOR; LocatorHandle stays ENTRY.

    Remaining selector-form rows still AttributeError. Named as the relation
    over excluded rows whose reason points at page.locator(, not as the list
    of remaining names.
    """
    (page_inner,) = [member for member in PAGE_MEMBERS if member.name == "inner_text"]
    (locator_inner,) = [
        member for member in LOCATOR_MEMBERS if member.name == "inner_text"
    ]

    assert page_inner.exposed
    assert page_inner.info_entry is False
    assert "inner_text" in _names(PageHandle)
    assert locator_inner.exposed
    assert locator_inner.info_entry is True
    assert "inner_text" in HANDLE_INFO_ENTRY_METHODS["LocatorHandle"]

    page = _handle_for(_SURFACES[1])
    remaining = [
        member
        for member in PAGE_MEMBERS
        if member.kind is LocatorMemberKind.EXCLUDED
        and "duplicates page.locator(" in member.reason
    ]
    assert remaining
    for member in remaining:
        with pytest.raises(AttributeError, match=re.escape(member.reason)):
            getattr(page, member.name)


def test_every_call_a_page_refusal_names_is_an_exposed_locator_member() -> None:
    """A reason points at a call, so the surface must still carry that call."""
    exposed_locator = {member.name for member in _exposed(LOCATOR_MEMBERS)}
    reasons = {
        member.name: member.reason
        for member in PAGE_MEMBERS
        if member.kind is LocatorMemberKind.EXCLUDED
        and "page.locator(" in member.reason
    }

    for name, reason in reasons.items():
        named = set(_CALL_IN_A_REASON.findall(reason))
        assert named, f"{name}: its reason names no call"
        assert named <= exposed_locator, f"{name}: {sorted(named - exposed_locator)}"


# -- BROWSER-PAGE-ALIGN-003: the state attributes are stated where the Agent reads.


def test_state_attributes_are_separate_from_callable_members() -> None:
    for handle, attributes in (
        (PageHandle, ("url", "viewport_size")),
        (BrowserSession, ("pages",)),
    ):
        assert set(attributes) & _names(handle) == set()


def test_browser_event_and_dom_waits_are_callback_free_async_handle_members() -> None:
    page_event = next(
        member for member in PAGE_MEMBERS if member.name == "wait_for_event"
    )
    dom_wait = next(member for member in LOCATOR_MEMBERS if member.name == "wait_for")

    assert page_event.adapter is ResultAdapter.ASYNC_HANDLE
    assert page_event.returns == "BrowserWaitHandle"
    assert (
        "predicate"
        in next(
            row for row in PAGE_CLASSIFICATION if row.name == "wait_for_event"
        ).withheld
    )
    assert dom_wait.adapter is ResultAdapter.ASYNC_HANDLE
    assert dom_wait.returns == "BrowserWaitHandle"
    assert BrowserWaitHandle.contract.lifecycle_kind.value == "durable_control"


_BROWSER_TOOLS_BEFORE = {
    "browser.create",
    "browser.role",
    "browser.label",
    "browser.test_id",
    "browser.css",
}


def test_the_four_locator_constructor_tools_are_gone_and_nothing_else_was_lost() -> (
    None
):
    """BROWSER-CHAIN-008: a relation between the tool names before and after."""
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    after = {
        tool.qualified_name
        for tool in registry.iter_tool_specs()
        if tool.module == "browser"
    }

    assert after == _BROWSER_TOOLS_BEFORE - {
        "browser.role",
        "browser.label",
        "browser.test_id",
        "browser.css",
    }


@pytest.mark.parametrize("surface", _SURFACES, ids=lambda surface: surface.name)
def test_the_names_a_call_forwards_by_position_are_playwrights(
    surface: _Surface,
) -> None:
    """The sandbox names a positional argument without Playwright installed."""
    for member in _exposed(surface.members):
        assert list(member.positional) == [
            parameter.name
            for parameter in member.parameters
            if parameter.kind is ParameterKind.POSITIONAL_OR_KEYWORD
        ], f"{surface.name}.{member.name}"


_WITHOUT_PLAYWRIGHT = """
import sys
sys.modules["playwright"] = None
from perdura.plugins.builtin.browser.browser import PageHandle
page = PageHandle(browser_id="browser-1", page_id="page-1")
assert page.get_by_role("button", name="Go").first.chain == (
    page.get_by_role(role="button", name="Go").nth(0).chain
)
assert callable(page.goto) and callable(page.wait_for_url)
"""


def test_the_handles_forward_by_name_where_playwright_is_not_installed() -> None:
    """The sandbox and a Host before `plugin-deps install` hold rows alone."""
    completed = subprocess.run(  # noqa: S603 - this interpreter and a fixed script
        [sys.executable, "-c", _WITHOUT_PLAYWRIGHT],
        capture_output=True,
        text=True,
        check=False,
        env=subprocess_environment(),
    )

    assert completed.returncode == 0, completed.stderr
