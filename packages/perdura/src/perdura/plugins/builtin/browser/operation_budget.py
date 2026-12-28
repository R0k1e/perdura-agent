"""The timeout one browser call passes to Playwright, and what it says when it cannot.

Playwright stops a wait inside its own driver, which cancelling the Python
awaitable does not. An in-Step call has no Agent-visible ``timeout``; the Host
grants Playwright ``IN_STEP_BOUND_MS`` or the remaining Step time. A durable
wait's ``timeout`` is Playwright's own milliseconds and reaches Playwright as
the Agent wrote it; this module is the one place that admits it. A durable
wait's Operation deadline is perdura's own clock, in seconds, and is converted
here too.

In native CodeRun execution a browser call takes its own ``timeout`` in Playwright
milliseconds, else the Context's ``operation_timeout`` in seconds, else its
declared default. A positive limit under ``NATIVE_MIN_TIMEOUT_MS`` is raised
to it. A durable wait returns a Handle immediately and runs on the Host
until its condition holds or that limit passes; the Agent awaits the Handle. A
page condition wait also checks at a cadence, which has a default and a floor.
"""

import math
from dataclasses import dataclass

from perdura.abi.execution.syscall_budget import (
    MIN_SECONDS,
    SyscallBudget,
    SyscallCeiling,
    operation_limit_seconds,
)
from perdura.plugins.builtin.browser.locator_members import (
    LOCATOR_TOOL_MODULE,
    LocatorMember,
    LocatorMemberKind,
)

PLAYWRIGHT_DEFAULT_TIMEOUT_MS = 30000
"""The timeout Playwright gives a call that names none, in milliseconds."""

_IN_STEP_CEILING = SyscallCeiling.SETTLE
_IN_STEP_CEILING_SECONDS = _IN_STEP_CEILING.seconds
if _IN_STEP_CEILING_SECONDS is None:
    raise RuntimeError("the in-Step browser ceiling must be a bounded class")

IN_STEP_BOUND_MS = int(_IN_STEP_CEILING_SECONDS * 1000)
"""How long a browser call waits when neither it nor its Context names a limit."""

NATIVE_MIN_TIMEOUT_MS = int(MIN_SECONDS * 1000)
"""The shortest limit a native browser call runs with; a shorter one is raised."""

CLOSE_BOUND_MS = PLAYWRIGHT_DEFAULT_TIMEOUT_MS
"""The longest closing a session waits for Playwright before ending its processes.

Playwright gives no timeout to closing a page, a browser or itself; this is the
limit it gives any call that names none, which a healthy close stays well
inside even on a loaded machine.
"""

PAGE_CONDITION_POLLING_MS = 1000
"""How often a page condition wait checks when the Agent names no polling."""

PAGE_CONDITION_MIN_POLLING_MS = 100
"""The shortest polling a page condition wait accepts, besides 'raf'."""

_NATIVE_TIMEOUT_SENTENCE = (
    "The timeout argument is milliseconds, as in Playwright, and overrides the "
    "Context's "
    "operation_timeout (seconds); with neither, the call waits at most "
    f"{IN_STEP_BOUND_MS} ms. A timeout below {NATIVE_MIN_TIMEOUT_MS} ms "
    f"is raised to {NATIVE_MIN_TIMEOUT_MS} ms."
)
_DURABLE_OUTCOME_SENTENCE = (
    "A wait takes timeout in milliseconds, else the Context's operation_timeout "
    f"in seconds, else {PLAYWRIGHT_DEFAULT_TIMEOUT_MS} ms. Positive limits under "
    f"{NATIVE_MIN_TIMEOUT_MS} ms rise to it. timeout=0 waits without a deadline."
    " Await the returned Handle for the wait's result, or its timeout failure."
)


def timeout_sentence(*, durable: bool) -> str:
    """The one statement of how long a browser call waits that the Agent reads.

    A durable wait's also says how its outcome is read.
    """

    if durable:
        return _DURABLE_OUTCOME_SENTENCE
    return _NATIVE_TIMEOUT_SENTENCE


def member_ceiling(member: LocatorMember) -> SyscallCeiling:
    """In-Step browser calls share the SETTLE class: Playwright ends the wait.

    Durable wait Handles do not occupy the Step; they do not read this
    ceiling. Navigation is an in-Step mutate: a load that needs longer uses
    ``wait_for_url`` / ``wait_for_load_state`` Handles.
    """

    del member
    return _IN_STEP_CEILING


def durable_counterpart(member: LocatorMember) -> str:
    """The durable call that waits for what an in-Step member could not."""

    if member.module == LOCATOR_TOOL_MODULE:
        return (
            "await locator.wait_for(state='visible') "
            "(or await locator.wait_for_function(...) for a condition)"
        )
    if member.kind is LocatorMemberKind.NAVIGATION:
        return "await page.wait_for_url(url) or await page.wait_for_load_state()"
    return "await page.wait_for_load_state()"


def default_timeout_ms(budget: SyscallBudget) -> int:
    """Playwright milliseconds for an in-Step call with no named timeout."""

    return budget.allowed_ms


def requested_timeout_ms(raw: object, *, call: str) -> float | None:
    """The ``timeout`` a call was made with, in Playwright milliseconds, or None."""

    if raw is None:
        return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int | float)
        or not math.isfinite(raw)
        or raw < 0
    ):
        raise ValueError(
            f"{call} requires timeout as a number of milliseconds, as in "
            f"Playwright; got timeout={raw!r}"
        )
    return float(raw)


@dataclass(frozen=True)
class DurableTimeout:
    """One durable wait's limit: what Playwright is given, and the Operation's."""

    playwright_ms: float
    """0 is Playwright's own 'no limit'."""

    operation_seconds: float | None
    """None submits the Operation with no deadline."""


def durable_timeout(
    raw: object, *, call: str, setting: float | None = None
) -> DurableTimeout:
    """A durable wait's ``timeout`` in milliseconds: omitted is Playwright's default.

    0 is Playwright's no-limit, and the Operation then has no deadline.
    """

    named_ms = requested_timeout_ms(raw, call=call)
    if named_ms == 0:
        return DurableTimeout(playwright_ms=0, operation_seconds=None)
    if named_ms is not None and named_ms < 1:
        raise ValueError(
            f"{call}: timeout={named_ms:g} ms is below Playwright's 1 ms "
            "resolution; pass 0 to wait without a limit"
        )
    return native_timeout(
        named_ms,
        call=call,
        setting=setting
        if setting is not None
        else PLAYWRIGHT_DEFAULT_TIMEOUT_MS / 1000,
    )


def native_timeout(raw: object, *, call: str, setting: float | None) -> DurableTimeout:
    """Select the native operation limit once, keeping Playwright's milliseconds."""

    named_ms = requested_timeout_ms(raw, call=call)
    seconds = operation_limit_seconds(
        _IN_STEP_CEILING,
        stated=None if named_ms is None else named_ms / 1000,
        setting=setting,
    )
    if seconds is None:
        raise RuntimeError("the native browser ceiling must be bounded")
    playwright_ms = (
        seconds * 1000 if named_ms is None else max(named_ms, NATIVE_MIN_TIMEOUT_MS)
    )
    return DurableTimeout(playwright_ms=playwright_ms, operation_seconds=seconds)


class BrowserCallNotFinished(Exception):
    """An in-Step browser call Playwright stopped at its timeout.

    Not a ``TimeoutError``: the syscall dispatcher reads that as the Step's own
    deadline. The message states what did not happen and what to do instead,
    and it is the Agent's sentence.
    """

    @property
    def agent_sentence(self) -> str:
        return str(self)


def not_finished(
    member: LocatorMember,
    *,
    budget_ms: float,
    matched: int | None,
    on_locator: bool,
    playwright_message: str,
) -> BrowserCallNotFinished:
    """The refusal for one in-Step call Playwright timed out.

    ``matched`` is how many elements the locator matched right after the
    timeout, or None when that could not be counted.
    """

    if not on_locator:
        what = "the page did not reach the state this call waits for"
    elif matched is None:
        what = "whether any element matched the locator is unknown"
    elif matched == 0:
        what = "0 elements matched the locator"
    else:
        noun = "element" if matched == 1 else "elements"
        what = f"{matched} {noun} matched the locator and none became actionable"
    return BrowserCallNotFinished(
        f"{member.operation}: did not finish within its {budget_ms:g} ms "
        f"call budget: {what}. Start {durable_counterpart(member)}, which "
        "returns a BrowserWaitHandle; or re-read the page with "
        f"page.aria_snapshot(mode='ai').\nPlaywright: {playwright_message}"
    )


__all__ = [
    "CLOSE_BOUND_MS",
    "IN_STEP_BOUND_MS",
    "NATIVE_MIN_TIMEOUT_MS",
    "PAGE_CONDITION_MIN_POLLING_MS",
    "PAGE_CONDITION_POLLING_MS",
    "BrowserCallNotFinished",
    "DurableTimeout",
    "default_timeout_ms",
    "durable_counterpart",
    "durable_timeout",
    "member_ceiling",
    "native_timeout",
    "not_finished",
    "requested_timeout_ms",
    "timeout_sentence",
]
