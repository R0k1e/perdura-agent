"""A browser timeout is Playwright milliseconds; in-Step calls are SETTLE."""

from __future__ import annotations

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import (
    RESERVE_SECONDS,
    SyscallBudget,
    SyscallCeiling,
)
from perdura.abi.plugin.sandbox_bindings import PluginHandleClassSpec
from perdura.app.plugin_host.tool_admission import handle_class_spec
from perdura.plugins.builtin.browser.browser import PageHandle
from perdura.plugins.builtin.browser.locator_handle import LocatorHandle
from perdura.plugins.builtin.browser.locator_members import ResultAdapter
from perdura.plugins.builtin.browser.locator_replay import wait_metadata
from perdura.plugins.builtin.browser.locator_surface import (
    KEYBOARD_MEMBERS,
    LOCATOR_MEMBERS,
    MOUSE_MEMBERS,
    PAGE_MEMBERS,
    SESSION_MEMBERS,
    TOUCHSCREEN_MEMBERS,
)
from perdura.plugins.builtin.browser.operation_budget import (
    IN_STEP_BOUND_MS,
    NATIVE_MIN_TIMEOUT_MS,
    PLAYWRIGHT_DEFAULT_TIMEOUT_MS,
    default_timeout_ms,
    durable_counterpart,
    durable_timeout,
    member_ceiling,
    native_timeout,
    requested_timeout_ms,
)

_NOW = 1_000.0
_MEMBERS = tuple(
    member for member in (*LOCATOR_MEMBERS, *PAGE_MEMBERS) if member.playwright_timeout
)


def _member(members, name: str):
    (member,) = [member for member in members if member.name == name]
    return member


_CLICK = _member(LOCATOR_MEMBERS, "click")
_WAIT_FOR = _member(LOCATOR_MEMBERS, "wait_for")
_PAGE_CONDITION = _member(PAGE_MEMBERS, "wait_for_function")
_LOCATOR_CONDITION = _member(LOCATOR_MEMBERS, "wait_for_function")


def _budget(remaining_seconds: float) -> SyscallBudget:
    return SyscallBudget.at(
        LocalDeadline(_NOW + remaining_seconds), member_ceiling(_CLICK), _NOW
    )


def test_every_in_step_member_is_settle_and_its_bound_is_that_ceiling() -> None:
    """BROWSER-SETTLE-001"""
    for member in (
        *LOCATOR_MEMBERS,
        *PAGE_MEMBERS,
        *SESSION_MEMBERS,
        *KEYBOARD_MEMBERS,
        *MOUSE_MEMBERS,
        *TOUCHSCREEN_MEMBERS,
    ):
        if not member.crosses_the_kernel:
            continue
        assert member_ceiling(member) is SyscallCeiling.SETTLE, member.operation
    assert SyscallCeiling.SETTLE.seconds is not None
    assert IN_STEP_BOUND_MS == SyscallCeiling.SETTLE.seconds * 1000


def test_in_step_default_is_the_bound() -> None:
    assert default_timeout_ms(_budget(60.0)) == IN_STEP_BOUND_MS


def test_in_step_default_is_what_the_step_has_left_when_that_is_less() -> None:
    """BROWSER-SETTLE-004: the reserve is kept before the class applies."""
    assert default_timeout_ms(_budget(RESERVE_SECONDS + 2.0)) == 2000


@given(st.integers(min_value=1, max_value=10**9))
@example(1)
@example(NATIVE_MIN_TIMEOUT_MS - 1)
@example(NATIVE_MIN_TIMEOUT_MS)
@example(NATIVE_MIN_TIMEOUT_MS + 1)
def test_a_durable_timeout_is_milliseconds_and_its_operation_is_seconds(
    requested: int,
) -> None:
    """BROWSER-PW-001-TIMEOUT-IS-PLAYWRIGHT-MILLISECONDS, for a durable wait."""
    timeout = durable_timeout(requested, call=_WAIT_FOR.operation)

    expected_ms = max(requested, NATIVE_MIN_TIMEOUT_MS)
    assert timeout.playwright_ms == expected_ms
    assert timeout.operation_seconds == expected_ms / 1000


@pytest.mark.parametrize("requested", [0, 0.0])
def test_a_durable_timeout_of_zero_has_no_limit(requested: object) -> None:
    """BROWSER-PW-003-DURABLE-TIMEOUT-ZERO-IS-PLAYWRIGHTS-NO-LIMIT"""
    timeout = durable_timeout(requested, call=_WAIT_FOR.operation)

    assert timeout.playwright_ms == 0
    assert timeout.operation_seconds is None


def test_an_omitted_durable_timeout_is_playwrights_default() -> None:
    """WAIT-TIMEOUT-DEFAULTS-TO-PLAYWRIGHTS: omitted is what Playwright omits."""
    omitted = durable_timeout(None, call=_WAIT_FOR.operation)
    named = durable_timeout(PLAYWRIGHT_DEFAULT_TIMEOUT_MS, call=_WAIT_FOR.operation)

    assert omitted == named
    assert omitted.operation_seconds == PLAYWRIGHT_DEFAULT_TIMEOUT_MS / 1000


@pytest.mark.parametrize("raw", [-1, 0.5, float("nan"), float("inf"), "7", True, []])
def test_a_timeout_that_is_not_a_playwright_millisecond_count_is_refused(
    raw: object,
) -> None:
    with pytest.raises(ValueError):
        durable_timeout(raw, call=_WAIT_FOR.operation)


@pytest.mark.parametrize("raw", [-1, float("nan"), "7", True, {}])
def test_an_in_step_timeout_that_is_not_a_number_is_refused(raw: object) -> None:
    with pytest.raises(ValueError):
        requested_timeout_ms(raw, call=_CLICK.operation)


def test_every_durable_counterpart_is_an_exposed_durable_wait() -> None:
    durable = {
        member.name
        for member in (*LOCATOR_MEMBERS, *PAGE_MEMBERS)
        if member.adapter is ResultAdapter.ASYNC_HANDLE
    }
    for member in _MEMBERS:
        if member.adapter is ResultAdapter.ASYNC_HANDLE:
            continue
        named = {name for name in durable if f".{name}(" in durable_counterpart(member)}
        assert named, member.operation


def test_a_durable_wait_with_no_named_timeout_waits_playwrights_default() -> None:
    """WAIT-TIMEOUT-DEFAULTS-TO-PLAYWRIGHTS, for every durable wait kind."""
    for member, arguments in (
        (_WAIT_FOR, {}),
        (_member(PAGE_MEMBERS, "wait_for_event"), {"event": "load"}),
        (_member(PAGE_MEMBERS, "wait_for_url"), {"url": "http://a.test/"}),
        (_member(PAGE_MEMBERS, "wait_for_load_state"), {}),
        (_PAGE_CONDITION, {"expression": "() => true"}),
        (_LOCATOR_CONDITION, {"expression": "(el) => true"}),
    ):
        _summary, timeout = wait_metadata(member, arguments)
        assert timeout == durable_timeout(None, call=member.operation), member.operation
        assert timeout.operation_seconds is not None, member.operation


def test_a_named_durable_timeout_reaches_playwright_as_named() -> None:
    _summary, timeout = wait_metadata(_WAIT_FOR, {"timeout": 2000})

    assert (timeout.playwright_ms, timeout.operation_seconds) == (2000, 2.0)


def test_a_page_condition_polls_every_second_unless_told_otherwise() -> None:
    """CONDITION-WAIT-POLLING: the default and the accepted values."""
    for arguments, polling in (
        ({}, 1000),
        ({"polling": 100}, 100),
        ({"polling": 2500.0}, 2500.0),
        ({"polling": "raf"}, "raf"),
    ):
        summary, _timeout = wait_metadata(
            _PAGE_CONDITION, {"expression": "() => true", **arguments}
        )
        assert summary == {"wait_kind": "page_function", "polling": polling}


@pytest.mark.parametrize("polling", [50, 0, -1, "mutation", True])
def test_a_page_condition_polling_below_100_ms_or_another_word_is_refused(
    polling: object,
) -> None:
    with pytest.raises(ValueError, match="polling"):
        wait_metadata(_PAGE_CONDITION, {"expression": "() => true", "polling": polling})


def test_a_locator_condition_summary_carries_only_its_kind() -> None:
    summary, _timeout = wait_metadata(
        _LOCATOR_CONDITION, {"expression": "(el, want) => true", "arg": "done"}
    )

    assert summary == {"wait_kind": "locator_function"}


def test_wait_for_returns_a_durable_handle_with_an_optional_timeout() -> None:
    (wait_for,) = (
        method for method in LocatorHandle.contract.methods if method.name == "wait_for"
    )

    assert wait_for.signature.endswith("-> BrowserWaitHandle")
    assert "timeout: float | None = None" in wait_for.signature


@pytest.mark.parametrize(
    ("requested", "setting", "seconds"),
    [(2000, 10, 2), (None, 3, 3), (None, None, 5)],
)
def test_native_wait_uses_the_shared_operation_limit(
    requested: int | None, setting: float | None, seconds: float
) -> None:
    timeout = native_timeout(requested, call=_WAIT_FOR.operation, setting=setting)
    assert timeout.operation_seconds == seconds
    assert timeout.playwright_ms == seconds * 1000


def test_native_signature_projects_from_the_admitted_browser_binding() -> None:
    declaration = handle_class_spec(PageHandle)
    admitted = PluginHandleClassSpec.model_validate_json(declaration.model_dump_json())
    legacy = admitted.contract
    native = admitted.native_contract(legacy)
    previous_methods = {method.name: method for method in legacy.methods}
    native_methods = {method.name: method for method in native.methods}

    assert previous_methods.keys() == native_methods.keys()
    assert "timeout:" not in previous_methods["goto"].signature
    assert "timeout: float | None = None" in native_methods["goto"].signature
    assert native_methods["goto"].kernel_ops == previous_methods["goto"].kernel_ops
    assert (
        native_methods["wait_for_url"].signature
        == previous_methods["wait_for_url"].signature
    )
    assert (
        native_methods["evaluate"].signature == previous_methods["evaluate"].signature
    )
