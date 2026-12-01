"""A callable that changes something never declares that it returns nothing.

Scenarios: RULE-001-MUTATION-NEVER-DECLARES-NONE, RULE-002-EXEMPTIONS-ARE-CLOSED,
RULE-006-THE-BROWSER-DEFERRAL-IS-NAMED-CLOSED-AND-SELF-EXPIRING.

The rule is enforced where a spec is built, so these tests build specs through
the public constructors and assert what is accepted and what is refused.
"""

from __future__ import annotations

import perdura.abi.tool.specification as specification
import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.specification import (
    DEFERRED_MUTATING_NONE,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleSpec,
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolResultEmission,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
    handle_method_contract,
)


def _method(
    name: str,
    *,
    effect: ToolEffect,
    return_kind: ToolReturnKind,
    return_text: str,
    emission: ToolResultEmission = ToolResultEmission.EMIT,
) -> HandleMethodSpec:
    return handle_method_contract(
        name,
        description="Do one thing.",
        signature=f"async def {name}() -> {return_text}",
        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
        return_kind=return_kind,
        gist=ToolGist.VALUE,
        result_emission=emission,
        kernel_ops=frozenset({f"test.{name}"}),
        effect=effect,
        result_authority=MessageAuthority.RUNTIME,
    )


def _handle(handle_type: str, *methods: HandleMethodSpec) -> HandleSpec:
    return HandleSpec(
        handle_type=handle_type,
        tier=HandleDisclosureTier.CHAIN,
        description="A test handle.",
        visible_prefix="test.thing",
        resource_type="thing",
        identity_fields=("thing_id",),
        custom_methods=methods,
    )


def _tool(
    *,
    effect: ToolEffect,
    return_kind: ToolReturnKind,
    return_text: str,
    emission: ToolResultEmission = ToolResultEmission.EMIT,
) -> ToolSpec:
    return ToolSpec(
        name="do_thing",
        description="Do one thing.",
        tier=ToolTier.SIGNED,
        signature=f"await do_thing() -> {return_text}",
        call_kind=ToolCallKind.LOCAL,
        return_kind=return_kind,
        gist=None if emission is ToolResultEmission.SUPPRESS else ToolGist.VALUE,
        result_emission=emission,
        effect=effect,
        result_authority=MessageAuthority.RUNTIME,
    )


_NONE_DECLARATIONS = st.sampled_from(
    [
        (ToolReturnKind.NONE, "None"),
        (ToolReturnKind.VALUE, "None"),
        (ToolReturnKind.NONE, "ControlStatusDict"),
    ]
)


@given(declaration=_NONE_DECLARATIONS)
def test_a_mutating_method_that_declares_none_is_refused(
    declaration: tuple[ToolReturnKind, str],
) -> None:
    return_kind, return_text = declaration

    with pytest.raises(ValueError, match=r"Thing\]\.change.*after-state"):
        _handle(
            "Thing",
            _method(
                "change",
                effect=ToolEffect.MUTATE,
                return_kind=return_kind,
                return_text=return_text,
            ),
        )


def test_the_same_declarations_are_accepted_when_nothing_is_changed() -> None:
    _handle(
        "Thing",
        _method(
            "wait",
            effect=ToolEffect.OBSERVE,
            return_kind=ToolReturnKind.NONE,
            return_text="None",
        ),
    )


def test_a_mutating_method_that_returns_a_shape_is_accepted() -> None:
    _handle(
        "Thing",
        _method(
            "change",
            effect=ToolEffect.MUTATE,
            return_kind=ToolReturnKind.VALUE,
            return_text="ThingStateDict",
        ),
    )


def test_a_handle_method_suppress_is_not_an_exemption() -> None:
    """Its result_emission is inert, so SUPPRESS would promise a silence not delivered."""

    with pytest.raises(ValueError, match="after-state"):
        _handle(
            "Thing",
            _method(
                "change",
                effect=ToolEffect.MUTATE,
                return_kind=ToolReturnKind.NONE,
                return_text="None",
                emission=ToolResultEmission.SUPPRESS,
            ),
        )


def test_a_tool_that_suppresses_its_row_may_return_nothing() -> None:
    _tool(
        effect=ToolEffect.MUTATE,
        return_kind=ToolReturnKind.NONE,
        return_text="None",
        emission=ToolResultEmission.SUPPRESS,
    )


@given(declaration=_NONE_DECLARATIONS)
def test_a_mutating_tool_that_emits_its_row_and_declares_none_is_refused(
    declaration: tuple[ToolReturnKind, str],
) -> None:
    return_kind, return_text = declaration

    with pytest.raises(ValueError, match="after-state"):
        _tool(
            effect=ToolEffect.MUTATE,
            return_kind=return_kind,
            return_text=return_text,
        )


def test_the_browser_deferral_is_a_closed_list_of_named_browser_callables() -> None:
    """RULE-006: named, browser-only, still closed."""

    browser_types = {
        "BrowserSession",
        "PageHandle",
        "LocatorHandle",
        "KeyboardHandle",
        "MouseHandle",
        "TouchscreenHandle",
    }
    handle_types = {entry.partition(".")[0] for entry in DEFERRED_MUTATING_NONE}
    methods = [entry.partition(".")[2] for entry in DEFERRED_MUTATING_NONE]

    assert handle_types <= browser_types
    assert all(methods) and all("." not in method for method in methods)
    # The named entries that still need one stay; navigate left the
    # generated surface, so it is not carried.
    assert {
        "LocatorHandle.click",
        "LocatorHandle.fill",
    } <= DEFERRED_MUTATING_NONE


def test_a_deferred_callable_is_accepted_only_under_its_own_handle_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        specification, "DEFERRED_MUTATING_NONE", frozenset({"PageHandle.reload"})
    )
    deferred = _method(
        "reload",
        effect=ToolEffect.MUTATE,
        return_kind=ToolReturnKind.NONE,
        return_text="None",
    )

    _handle("PageHandle", deferred)
    with pytest.raises(ValueError, match=r"OtherHandle\]\.reload"):
        _handle("OtherHandle", deferred)


def test_a_deferral_entry_that_is_no_longer_needed_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        specification, "DEFERRED_MUTATING_NONE", frozenset({"PageHandle.reload"})
    )
    fixed = _method(
        "reload",
        effect=ToolEffect.MUTATE,
        return_kind=ToolReturnKind.VALUE,
        return_text="PageActionDict",
    )

    with pytest.raises(ValueError, match=r"PageHandle\]\.reload.*deferral"):
        _handle("PageHandle", fixed)
