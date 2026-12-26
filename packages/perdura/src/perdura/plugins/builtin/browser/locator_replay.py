"""Host side of the Agent's browser surface: replay a recorded chain, then make one call.

The sandbox sends the Agent's own calls as data. Here they are rebuilt on the
real Playwright Page or Frame with `getattr` -- a call is called, and a chain
attribute such as `content_frame` is read -- so the locator the Host holds is
exactly the one the same calls make in Playwright, and the member is then called
with the arguments bound to Playwright's own parameters. A member of the Page
itself has no chain: it is called on the Page. This module adds no locator
semantics of its own. It adds text to one Playwright failure only: an in-Step
call Playwright stopped at its timeout says what did not happen.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import SyscallBudget
from perdura.abi.tool.handle_ready import BrowserWaitKind
from perdura.plugins.builtin.browser.browser_navigation import (
    navigate_once_more_on_reset,
)
from perdura.plugins.builtin.browser.browser_results import (
    BROWSER_READ_CHAR_BUDGET,
    exceeds_read_budget,
)
from perdura.plugins.builtin.browser.browser_summaries import (
    navigation_response,
    summarize,
)
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitResult
from perdura.plugins.builtin.browser.locator_chain import (
    LocatorStep,
    NestedChain,
    RegexValue,
    WireObject,
    WireValue,
    parse_chain,
    parse_wire_arguments,
)
from perdura.plugins.builtin.browser.locator_members import (
    PAGE_TOOL_MODULE,
    SAVE_PATH_PARAMETER,
    InputDevice,
    LocatorMember,
    LocatorMemberKind,
    ResultAdapter,
    bind_member_arguments,
)
from perdura.plugins.builtin.browser.locator_surface import (
    LOCATOR_MEMBERS,
    SCOPE_MEMBERS,
)
from perdura.plugins.builtin.browser.operation_budget import (
    PAGE_CONDITION_MIN_POLLING_MS,
    PAGE_CONDITION_POLLING_MS,
    BrowserCallNotFinished,
    DurableTimeout,
    default_timeout_ms,
    durable_timeout,
    member_ceiling,
    not_finished,
)
from perdura.plugins.builtin.browser.playwright_api import (
    PlaywrightError,
    PlaywrightTimeoutError,
    async_api,
)

if TYPE_CHECKING:
    from playwright.async_api import JSHandle

_CHAIN_STEPS = frozenset(
    member.name for member in LOCATOR_MEMBERS if member.kind is LocatorMemberKind.CHAIN
)
_ATTRIBUTE_STEPS = frozenset(
    member.name
    for member in LOCATOR_MEMBERS
    if member.kind is LocatorMemberKind.CHAIN and member.attribute
)
"""Chain steps that are Playwright properties: the Host reads them, not calls them."""
_SCOPE_STEPS = frozenset(member.name for member in SCOPE_MEMBERS)

SUPPORTED_PAGE_WAIT_EVENTS = frozenset({"load", "domcontentloaded", "close", "crash"})


def _page_condition_polling(raw: object, *, call: str) -> float | str:
    if raw is None:
        return PAGE_CONDITION_POLLING_MS
    if raw == "raf" and isinstance(raw, str):
        return raw
    if (
        isinstance(raw, int | float)
        and not isinstance(raw, bool)
        and raw >= PAGE_CONDITION_MIN_POLLING_MS
    ):
        return raw
    raise ValueError(
        f"{call} requires polling to be 'raf' or a number of milliseconds of at "
        f"least {PAGE_CONDITION_MIN_POLLING_MS}; got polling={raw!r}. Omit it to "
        f"check every {PAGE_CONDITION_POLLING_MS} ms."
    )


def wait_metadata(
    member: LocatorMember, arguments: object
) -> tuple[dict[str, object], DurableTimeout]:
    """Validate a durable wait's data and return its summary fields and timeout.

    The timeout is Playwright's milliseconds: omitted, Playwright's default;
    0, no limit (``operation_budget.durable_timeout``).
    """

    wire = parse_wire_arguments(arguments)
    kwargs = bind_member_arguments(
        member, (), {name: rebuild(value, object()) for name, value in wire.items()}
    )
    timeout = durable_timeout(kwargs.get("timeout"), call=member.operation)

    if member.name == "wait_for_event":
        event = kwargs.get("event")
        if not isinstance(event, str) or event not in SUPPORTED_PAGE_WAIT_EVENTS:
            supported = ", ".join(sorted(SUPPORTED_PAGE_WAIT_EVENTS))
            raise ValueError(
                f"{member.operation} supports only serializable lifecycle events "
                f"({supported}); got event={event!r}"
            )
        return {"wait_kind": "page_event", "event": event}, timeout

    if member.name == "wait_for":
        state = kwargs.get("state") or "visible"
        if not isinstance(state, str) or state not in {
            "attached",
            "detached",
            "hidden",
            "visible",
        }:
            raise ValueError(
                f"{member.operation} requires state to be one of attached, "
                f"detached, hidden, visible; got state={state!r}"
            )
        return {"wait_kind": "locator_state", "state": state}, timeout

    if member.name == "wait_for_url":
        url = kwargs.get("url")
        if not isinstance(url, str | re.Pattern):
            raise ValueError(
                f"{member.operation} requires url as a string or re.Pattern; "
                f"got url={url!r}"
            )
        wait_until = kwargs.get("wait_until")
        summary: dict[str, object] = {"wait_kind": "page_url", "url": url}
        if wait_until is not None:
            summary["wait_until"] = wait_until
        return summary, timeout

    if member.name == "wait_for_load_state":
        state = kwargs.get("state") or "load"
        if not isinstance(state, str) or state not in {
            "domcontentloaded",
            "load",
            "networkidle",
        }:
            raise ValueError(
                f"{member.operation} requires state to be one of "
                "domcontentloaded, load, networkidle; got state={state!r}"
            )
        return {"wait_kind": "page_load", "state": state}, timeout

    if member.name == "wait_for_function":
        _require_expression(kwargs.get("expression"), call=member.operation)
        if member.module == PAGE_TOOL_MODULE:
            polling = _page_condition_polling(
                kwargs.get("polling"), call=member.operation
            )
            return {"wait_kind": "page_function", "polling": polling}, timeout
        return {"wait_kind": "locator_function"}, timeout

    raise ValueError(
        f"{member.operation}: no durable browser wait implementation is registered"
    )


def _require_expression(expression: object, *, call: str) -> None:
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError(
            f"{call} requires expression as JavaScript source text; "
            f"got expression={expression!r}"
        )


def rebuild(value: WireValue, root: object) -> object:
    """One wire value, as the Python object Playwright takes for it."""
    if isinstance(value, NestedChain):
        return replay(root, value.steps)
    if isinstance(value, RegexValue):
        return re.compile(value.pattern, value.flags)
    if isinstance(value, WireObject):
        return {key: rebuild(item, root) for key, item in value.entries.items()}
    if isinstance(value, list):
        return [rebuild(item, root) for item in value]
    return value


_DRIVER_GRACE_SECONDS = 1.0


async def await_driver_result(call: Awaitable[object], timeout_ms: object) -> object:
    """Await one Playwright call, and stop if its driver never answers.

    The timeout passed to Playwright is enforced in the driver. A driver that
    never writes the result back leaves the await pending, so this also stops
    the wait one second after that bound.
    """

    if (
        isinstance(timeout_ms, int | float)
        and not isinstance(timeout_ms, bool)
        and timeout_ms >= 1
    ):
        return await asyncio.wait_for(
            call, timeout=timeout_ms / 1000 + _DRIVER_GRACE_SECONDS
        )
    return await call


def replay(root: object, steps: tuple[LocatorStep, ...]) -> object:
    """Make the recorded calls on `root`, a Playwright Page or Frame, in order."""
    current = root
    for index, step in enumerate(steps):
        allowed = _SCOPE_STEPS if index == 0 else _CHAIN_STEPS
        if step.method not in allowed:
            raise ValueError(
                f"{step.method!r} is not a call that can start or continue a "
                "locator here"
            )
        method = getattr(current, step.method, None)
        if method is None:
            raise ValueError(
                f"{step.method}: Playwright's {type(current).__name__} has no "
                f"{step.method}; a frame_locator(...) leads into an iframe, so "
                "select an element inside it before using this call"
            )
        if step.method in _ATTRIBUTE_STEPS:
            current = method
            continue
        current = method(
            **{name: rebuild(value, root) for name, value in step.kwargs.items()}
        )
    return current


def member_target(root: object, member: LocatorMember, chain: object) -> object:
    if member.input_device is not None:
        if not isinstance(root, async_api().Page):
            raise TypeError(f"{member.operation}: input requires an authorized Page")
        if chain:
            raise ValueError(
                f"{member.operation}: an input device cannot carry a locator chain"
            )
        match member.input_device:
            case InputDevice.KEYBOARD:
                return root.keyboard
            case InputDevice.MOUSE:
                return root.mouse
            case InputDevice.TOUCHSCREEN:
                return root.touchscreen
    return replay(root, parse_chain(chain).steps) if chain else root


async def call_member(
    root: object,
    member: LocatorMember,
    *,
    chain: object,
    arguments: object,
    deadline: LocalDeadline,
    native_limit: DurableTimeout | None = None,
) -> dict[str, object]:
    """Replay `chain` on `root`, call `member` on what it reaches, and answer.

    A member of the Page has no chain, so it is called on `root` itself. The answer
    is `{"value": ...}` holding Playwright's own value -- a string, a number, a
    boolean, a list, a dict or None -- or `{"too_large": n}` when a structured
    value is longer than one read may be. A string is passed through unchanged;
    a structured value is never cut: the Agent's own code raises the refusal
    from the size, so it is a ValueError there.
    """
    target: Any = member_target(root, member, chain)
    wire = parse_wire_arguments(arguments)
    if member.kind is LocatorMemberKind.SCREENSHOT and SAVE_PATH_PARAMETER in wire:
        raise ValueError(
            f"{member.operation}: {SAVE_PATH_PARAMETER} names a file the Task "
            "writes itself; the Host saves nothing at a path it is given"
        )
    if native_limit is not None:
        wire.pop("timeout", None)
    kwargs = bind_member_arguments(
        member, (), {name: rebuild(value, root) for name, value in wire.items()}
    )
    playwright_name = (
        "count" if member.adapter is ResultAdapter.LOCATOR_LIST else member.name
    )
    action = getattr(target, playwright_name, None)
    if action is None:
        raise ValueError(
            f"{member.operation}: the locator ends at a frame_locator(...), and "
            f"Playwright's FrameLocator has no {member.name}; select an element "
            "inside the frame first, for example with get_by_role(...)"
        )
    granted: list[float] = []
    started = asyncio.get_running_loop().time()

    def remaining_ms() -> float:
        if native_limit is None:
            return default_timeout_ms(
                SyscallBudget.of(deadline, member_ceiling(member))
            )
        remaining = (
            native_limit.playwright_ms
            - (asyncio.get_running_loop().time() - started) * 1000
        )
        if remaining <= 0:
            raise TimeoutError(f"{member.operation} exceeded its operation timeout")
        return max(1, remaining)

    async def attempt() -> object:
        call_kwargs = dict(kwargs)
        if member.playwright_timeout:
            # Computed at each attempt, from what the Step has left then.
            call_kwargs["timeout"] = remaining_ms()
            granted.append(call_kwargs["timeout"])
        return await await_driver_result(
            action(**call_kwargs),
            (
                remaining_ms()
                if native_limit is not None and not member.playwright_timeout
                else call_kwargs.get("timeout")
            ),
        )

    try:
        if member.kind is LocatorMemberKind.NAVIGATION:
            result = await navigate_once_more_on_reset(
                target,
                attempt,
                call=member.operation,
                settle_seconds=lambda: remaining_ms() / 1000,
            )
        else:
            result = await attempt()
    except PlaywrightTimeoutError as error:
        if native_limit is not None:
            raise TimeoutError(str(error)) from error
        if not granted:
            raise
        raise await _not_finished(
            member,
            target,
            deadline=deadline,
            budget_ms=granted[-1],
            error=error,
        ) from error
    return encode_result(member, result)


async def _not_finished(
    member: LocatorMember,
    target: object,
    *,
    deadline: LocalDeadline,
    budget_ms: float,
    error: PlaywrightTimeoutError,
) -> BrowserCallNotFinished:
    """Say what an in-Step call Playwright stopped did not do.

    For a locator, one count() right after the timeout says whether nothing
    matched or what matched never became actionable. The count is bounded by
    what the Step has left, and a count that cannot be made is reported as
    unknown rather than hiding the timeout it explains.
    """

    on_locator = isinstance(target, async_api().Locator)
    matched: int | None = None
    if on_locator:
        budget = SyscallBudget.of(deadline, member_ceiling(member))
        if not budget.refused:
            try:
                matched = await asyncio.wait_for(
                    target.count(), timeout=budget.allowed_seconds
                )
            except (TimeoutError, PlaywrightError):
                matched = None
    return not_finished(
        member,
        budget_ms=budget_ms,
        matched=matched,
        on_locator=on_locator,
        playwright_message=error.message,
    )


async def condition_held_at_start(
    root: object,
    member: LocatorMember,
    *,
    chain: object,
    arguments: object,
    deadline: LocalDeadline,
) -> bool | None:
    """Whether a condition wait's own condition already holds, checked once.

    The Host asks Playwright the wait's own question one time before the wait
    starts: the expression evaluated with the same ``arg``, the locator's
    state, the URL matched as ``wait_for_url`` matches it, or the load state
    compared. An event wait has no condition, so it answers ``None``. A check
    Playwright refuses (a throwing expression, an ambiguous locator) or that
    does not answer within what the Step allows an in-Step call leaves it
    unknown, ``None`` too; the wait itself still starts and reports its own
    outcome.
    """

    if member.name == "wait_for_event":
        return None
    try:
        return await asyncio.wait_for(
            _condition_check(root, member, chain=chain, arguments=arguments),
            timeout=max(
                SyscallBudget.of(deadline, member_ceiling(member)).allowed_seconds,
                0.0,
            ),
        )
    except (PlaywrightError, TimeoutError):
        return None


async def _condition_check(
    root: object,
    member: LocatorMember,
    *,
    chain: object,
    arguments: object,
) -> bool:
    target: Any = replay(root, parse_chain(chain).steps) if chain else root
    summary, _timeout = wait_metadata(member, arguments)
    if member.name == "wait_for":
        state = summary["state"]
        if state == "visible":
            return bool(await target.is_visible())
        if state == "hidden":
            return bool(await target.is_hidden())
        matched = await target.count()
        return matched > 0 if state == "attached" else matched == 0
    if member.name == "wait_for_url":
        # Playwright's own wait answers at once when the URL already matches
        # and the load state it names is reached; 1 ms is its shortest bound.
        kwargs: dict[str, object] = {"timeout": 1}
        wait_until = summary.get("wait_until")
        if wait_until is not None:
            kwargs["wait_until"] = wait_until
        try:
            await target.wait_for_url(summary["url"], **kwargs)
        except PlaywrightTimeoutError:
            return False
        return True
    if member.name == "wait_for_load_state":
        try:
            await target.wait_for_load_state(summary["state"], timeout=1)
        except PlaywrightTimeoutError:
            return False
        return True
    wire = parse_wire_arguments(arguments)
    kwargs = bind_member_arguments(
        member, (), {name: rebuild(item, root) for name, item in wire.items()}
    )
    if member.module != PAGE_TOOL_MODULE and await target.count() == 0:
        return False
    met = await target.evaluate_handle(kwargs["expression"], kwargs.get("arg"))
    try:
        return bool(await met.evaluate("value => !!value"))
    finally:
        await met.dispose()


async def wait_member(
    root: object,
    member: LocatorMember,
    *,
    chain: object,
    arguments: object,
    held_at_start: bool | None,
    native_limit: DurableTimeout | None = None,
) -> dict[str, object]:
    """Run one explicitly supported Playwright wait and return its result.

    Every wait commits one ``BrowserWaitResult``: its kind, the JSON a page
    condition returned (null for every other kind), and ``held_at_start``,
    which ``condition_held_at_start`` answered before the wait started.
    """

    target: Any = replay(root, parse_chain(chain).steps) if chain else root
    summary, timeout = wait_metadata(member, arguments)
    timeout_ms = (timeout if native_limit is None else native_limit).playwright_ms
    wait_kind = BrowserWaitKind(str(summary["wait_kind"]))
    value: object = None

    if member.name == "wait_for_event":
        await target.wait_for_event(summary["event"], timeout=timeout_ms)
    elif member.name == "wait_for":
        await target.wait_for(state=summary["state"], timeout=timeout_ms)
    elif member.name == "wait_for_url":
        kwargs = {"timeout": timeout_ms}
        wait_until = summary.get("wait_until")
        if wait_until is not None:
            kwargs["wait_until"] = wait_until
        await target.wait_for_url(summary["url"], **kwargs)
    elif member.name == "wait_for_load_state":
        await target.wait_for_load_state(summary["state"], timeout=timeout_ms)
    elif member.name == "wait_for_function":
        wire = parse_wire_arguments(arguments)
        kwargs = bind_member_arguments(
            member, (), {name: rebuild(item, root) for name, item in wire.items()}
        )
        condition = {
            "expression": kwargs["expression"],
            "arg": kwargs.get("arg"),
            "timeout": timeout_ms,
        }
        if "polling" not in summary:
            await target.wait_for_function(**condition)
        else:
            met = await target.wait_for_function(
                **condition, polling=summary["polling"]
            )
            value = await _condition_value(member, met)
    else:
        raise ValueError(
            f"{member.operation}: no durable browser wait implementation is registered"
        )
    return BrowserWaitResult.model_validate(
        {"wait_kind": wait_kind, "value": value, "held_at_start": held_at_start}
    ).model_dump(mode="json")


async def _condition_value(member: LocatorMember, met: JSHandle) -> object:
    """The JSON a page condition returned, read once; its JSHandle is disposed."""

    try:
        if met.as_element() is not None:
            raise ValueError(
                f"{member.operation}: the condition returned a DOM node, and its "
                "value must be JSON; return plain data such as the element's text "
                "or attributes"
            )
        value = await met.json_value()
    finally:
        await met.dispose()
    encoded = encode_result(member, value)
    # encode_result passes a string through at any length; a condition's value
    # is bounded whatever its type, because it is stored in the Operation.
    size = encoded.get("too_large")
    if size is None and isinstance(value, str):
        string_size = len(json.dumps(value, ensure_ascii=False))
        size = string_size if exceeds_read_budget(string_size) else None
    if size is not None:
        raise ValueError(
            f"{member.operation}: the condition's value is {size} "
            "characters as JSON, over the browser read budget of "
            f"{BROWSER_READ_CHAR_BUDGET}; return less, such as a count or only "
            "the items that changed"
        )
    return encoded["value"]


def encode_result(member: LocatorMember, result: object) -> dict[str, object]:
    if member.kind is LocatorMemberKind.SCREENSHOT:
        if not isinstance(result, bytes):
            raise ValueError(
                f"{member.operation}: Playwright returned {type(result).__name__}, "
                "not bytes"
            )
        return {"value": base64.b64encode(result).decode("ascii")}
    if member.adapter is ResultAdapter.LOCATOR_LIST:
        return {"value": result}
    if member.adapter is ResultAdapter.RESPONSE:
        result = navigation_response(result)
    if member.adapter is ResultAdapter.SUMMARY:
        result = summarize(member.name, result)
    if isinstance(result, str):
        return {"value": result}
    try:
        encoded = json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"{member.operation}: the result is a {type(result).__name__}, which "
            "cannot be returned to the Agent as JSON"
        ) from error
    if exceeds_read_budget(len(encoded)):
        return {"too_large": len(encoded)}
    return {"value": result}
