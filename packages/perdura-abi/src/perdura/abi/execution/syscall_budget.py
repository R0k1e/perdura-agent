"""How long one syscall may run inside the Step that makes it.

Four scopes used to bound one syscall and three of them read the same absolute
instant, so a syscall that outlived its guard died with its Step instead of
raising something the Agent could catch. This module is the one authority that
orders them: what a syscall is allowed is the smaller of its declared class
ceiling and what the Step has left once a reserve is kept for reporting the
answer, and a syscall that cannot be run and reported inside that is refused
before it starts.

Nothing else states a reserve, a minimum, a ceiling or a refusal. The kernel
dispatch guard reads this, and so does the one provider that must bound itself
because cancelling a Python awaitable does not stop it. It also states what a
ceiling does not count: runtime Command admission, a runtime Actor recording a
Command the provider submitted, and the runtime reading a Context's rows.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum, unique

import anyio
from perdura.abi.execution.deadline import LocalDeadline

RESERVE_SECONDS = 5.0
"""Left for the terminal commit, the reply, and the Step's own exec result.

The measured cost of one whole host pipeline for a syscall that does no work is
p95 4.85 s and max 7.41 s in a loaded evaluation host; the part that lies after
the guard fires is roughly half of it. This is the number to revisit when
per-syscall latency stops growing with Step index.
"""

MIN_SECONDS = 1.0
"""Below this a syscall cannot be run and reported, so it is not started."""

HOOK_TIMEOUT_SECONDS = 1.0
"""Wall-clock bound for one selected plugin hook, independent of provider work."""


@unique
class SyscallCeiling(StrEnum):
    """The longest one syscall of this kind may run, whatever the Step allows."""

    LOCAL = "local"
    INLINE = "inline"
    SETTLE = "settle"
    EXTERNAL = "external"
    STEP = "step"

    @property
    def seconds(self) -> float | None:
        """The class ceiling, or `None` for a class bounded only by the Step."""

        return _CEILING_SECONDS[self]


_CEILING_SECONDS: dict[SyscallCeiling, float | None] = {
    # Work of the Host itself: reads or commits runtime-owned state, copies or
    # renders a file, hands a value to the secret store, spawns a local process
    # and returns, or returns a Handle whose work runs later. How long it takes
    # is the machine's, so a clock would only call finished work unknown.
    SyscallCeiling.LOCAL: None,
    # The default of an undeclared registration, and a short call that reaches
    # a process or service the runtime does not own, such as closing one.
    SyscallCeiling.INLINE: 1.0,
    # Waits for what may never come, such as an element of a page. Its provider
    # ends the wait itself (`SyscallEnforcement.PROVIDER`) and says what did not
    # happen, so the Agent learns of it soon and not as an unknown outcome.
    SyscallCeiling.SETTLE: 5.0,
    # One round trip to a service, process or page the runtime does not own.
    SyscallCeiling.EXTERNAL: 20.0,
    # A nested model call, or a wait bounded by an argument the Agent chose.
    SyscallCeiling.STEP: None,
}


def operation_limit_seconds(
    ceiling: SyscallCeiling,
    *,
    stated: float | None = None,
    setting: float | None = None,
) -> float | None:
    """How long one call may run: the first stated of three limits.

    The call's own `timeout=` comes first, then the Agent's
    `operation_timeout` setting, then the default the tool declares with its
    class. A class without a number of its own -- `LOCAL` and `STEP` -- carries
    no wall clock, so only the call's own `timeout=` bounds it. The Runtime
    sets a floor and no ceiling: a stated limit below `MIN_SECONDS` is raised
    to it.
    """

    if stated is not None:
        return max(MIN_SECONDS, stated)
    default = ceiling.seconds
    if default is None:
        return None
    if setting is not None:
        return max(MIN_SECONDS, setting)
    return default


@unique
class SyscallEnforcement(StrEnum):
    """Who stops a syscall that outlives its budget."""

    GUARD = "guard"
    PROVIDER = "provider"


@dataclass(frozen=True)
class SyscallBudget:
    """What one Step allows one syscall, once the reserve is kept."""

    ceiling: SyscallCeiling
    remaining_seconds: float
    available_seconds: float
    allowed_seconds: float
    # The limit `operation_limit_seconds` chose, or None when the class's own
    # number, or none, applies.
    limit_seconds: float | None = None

    @classmethod
    def of(
        cls,
        deadline: LocalDeadline,
        ceiling: SyscallCeiling,
        *,
        stated: float | None = None,
        setting: float | None = None,
    ) -> SyscallBudget:
        return cls.at(
            deadline, ceiling, anyio.current_time(), stated=stated, setting=setting
        )

    @classmethod
    def at(
        cls,
        deadline: LocalDeadline,
        ceiling: SyscallCeiling,
        monotonic_now: float,
        *,
        stated: float | None = None,
        setting: float | None = None,
    ) -> SyscallBudget:
        remaining_seconds = deadline.remaining_seconds(monotonic_now)
        # An idle-only deadline imposes no total wall clock, and Step-admission
        # work such as eager MCP activation runs under one. There is then
        # nothing to keep a reserve out of and nothing to be too late for: the
        # class ceiling is the whole bound, and a `LOCAL` or `STEP` operation
        # has none.
        available_seconds = (
            remaining_seconds
            if math.isinf(remaining_seconds)
            else remaining_seconds - RESERVE_SECONDS
        )
        cap = operation_limit_seconds(ceiling, stated=stated, setting=setting)
        allowed_seconds = (
            available_seconds if cap is None else min(cap, available_seconds)
        )
        return cls(
            ceiling=ceiling,
            remaining_seconds=remaining_seconds,
            available_seconds=available_seconds,
            allowed_seconds=allowed_seconds,
            limit_seconds=None if cap == ceiling.seconds else cap,
        )

    @property
    def refused(self) -> bool:
        """Whether this syscall is too late to run and report inside its Step."""

        return self.allowed_seconds < MIN_SECONDS

    @property
    def allowed_ms(self) -> int:
        return self._milliseconds(self.allowed_seconds, "allowed")

    def _milliseconds(self, seconds: float, field: str) -> int:
        """A whole number of milliseconds, for a provider that takes one.

        A provider bounding itself needs a number, so an unbounded budget -- a
        `LOCAL` or `STEP` operation under an idle-only deadline -- is refused here by name
        rather than reaching the provider as an overflow.
        """

        if not math.isfinite(seconds):
            raise ValueError(
                "SyscallBudget: a provider that bounds itself needs a bounded "
                f"budget; {field}_seconds={seconds!r} ceiling={self.ceiling.value!r}"
            )
        return math.floor(seconds * 1000)

    @property
    def stated_ceiling_seconds(self) -> int:
        """The ceiling as the Agent is told it, in whole seconds.

        A declared class states its own number, and a stated limit its own,
        which is the same in every Step, so two uncaught timeouts of one call
        carry one signature. The `LOCAL` and `STEP` classes have no number of
        their own: what they state is what this Step allowed.
        """

        cap = self.ceiling.seconds if self.limit_seconds is None else self.limit_seconds
        if cap is None:
            return max(0, math.floor(self.allowed_seconds))
        return math.floor(cap)


class SyscallCeilingScope:
    """The guard's scope for one provider call, and what it does not count.

    A class ceiling bounds the provider's own work. Command admission, an
    Actor committing a Command and a read of a Context's rows are runtime work,
    and on a loaded Host either alone can outlive a one-second ceiling. Awaited
    work takes the time it takes, and only reading its result is the call's own.
    While such a wait is in flight the scope is bounded by what the Step has
    available instead, and when the last overlapping wait ends the ceiling
    resumes with the time the waits took added back. A wait for a person's
    decision is not bounded at all: neither the ceiling nor what the Step has
    available counts it, so a call approved late still has its whole limit.
    A scope that also covers the admission counts again, whole, from the start.
    """

    def __init__(
        self,
        scope: anyio.CancelScope,
        *,
        allowed_seconds: float,
        available_deadline: float,
    ) -> None:
        self._scope = scope
        self._allowed_seconds = allowed_seconds
        self._thread = threading.get_ident()
        self._ceiling_deadline = scope.deadline
        self._available_deadline = available_deadline
        self._waits = 0
        self.excluded_seconds = 0.0
        """The time taken out so far; overlapping waits count once."""
        self._wait_started_at = 0.0
        self._person_waits = 0
        self._person_started_at = 0.0
        self._open = True

    def runs_here(self) -> bool:
        """Whether this is the thread of the call, whose loop keeps its time."""

        return self._thread == threading.get_ident()

    def close(self) -> None:
        """End the call: a task it started that asks later moves nothing."""

        self._open = False

    @contextmanager
    def runtime_record(self) -> Iterator[None]:
        with self._excluded(person=False):
            yield

    @contextmanager
    def person_decision(self) -> Iterator[None]:
        with self._excluded(person=True):
            yield

    @contextmanager
    def start(self) -> Iterator[None]:
        with self._excluded(person=False):
            yield
            # The end of this wait adds its time back.
            self._ceiling_deadline = self._wait_started_at + self._allowed_seconds

    @contextmanager
    def _excluded(self, *, person: bool) -> Iterator[None]:
        if not self._open:
            yield
            return
        now = anyio.current_time()
        if self._waits == 0:
            self._wait_started_at = now
        self._waits += 1
        if person:
            if self._person_waits == 0:
                self._person_started_at = now
            self._person_waits += 1
        self._arm()
        try:
            yield
        finally:
            now = anyio.current_time()
            self._waits -= 1
            if person:
                self._person_waits -= 1
                if self._person_waits == 0:
                    self._available_deadline += now - self._person_started_at
            if self._waits == 0:
                self.excluded_seconds += now - self._wait_started_at
                self._ceiling_deadline += now - self._wait_started_at
            if self._open:
                self._arm()

    def _arm(self) -> None:
        if self._person_waits:
            self._scope.deadline = math.inf
        elif self._waits:
            self._scope.deadline = self._available_deadline
        else:
            self._scope.deadline = min(self._ceiling_deadline, self._available_deadline)


_ACTIVE_CEILING: ContextVar[SyscallCeilingScope | None] = ContextVar(
    "perdura_active_syscall_ceiling", default=None
)


@contextmanager
def syscall_ceiling(
    scope: anyio.CancelScope,
    budget: SyscallBudget,
    *,
    entered_at: float,
) -> Iterator[SyscallCeilingScope]:
    """Make `scope` the ceiling a provider call's Actor waits are taken out of.

    `entered_at` is the monotonic instant `budget` was computed at, so the
    available deadline is the same instant the budget's own figures describe.
    """

    ceiling = SyscallCeilingScope(
        scope,
        allowed_seconds=budget.allowed_seconds,
        available_deadline=entered_at + budget.available_seconds,
    )
    token = _ACTIVE_CEILING.set(ceiling)
    try:
        yield ceiling
    finally:
        ceiling.close()
        _ACTIVE_CEILING.reset(token)


@contextmanager
def outside_the_syscall_ceiling_for_a_person() -> Iterator[None]:
    """Wait for a person's decision without counting it against the call."""

    ceiling = _ACTIVE_CEILING.get()
    if ceiling is None:
        yield
        return
    with ceiling.person_decision():
        yield


@contextmanager
def starting_under_the_syscall_ceiling() -> Iterator[None]:
    """Commit the start of a call, from which its ceiling counts."""

    ceiling = _ACTIVE_CEILING.get()
    if ceiling is None:
        yield
        return
    with ceiling.start():
        yield


@contextmanager
def outside_the_syscall_ceiling() -> Iterator[None]:
    """Wait for the runtime, or for other work to end, outside a call's ceiling.

    On a worker thread of the call it leaves the ceiling as it is.
    """

    ceiling = _ACTIVE_CEILING.get()
    if ceiling is None or not ceiling.runs_here():
        yield
        return
    with ceiling.runtime_record():
        yield


__all__ = [
    "HOOK_TIMEOUT_SECONDS",
    "MIN_SECONDS",
    "RESERVE_SECONDS",
    "SyscallBudget",
    "SyscallCeiling",
    "SyscallCeilingScope",
    "SyscallEnforcement",
    "operation_limit_seconds",
    "outside_the_syscall_ceiling",
    "outside_the_syscall_ceiling_for_a_person",
    "starting_under_the_syscall_ceiling",
    "syscall_ceiling",
]
