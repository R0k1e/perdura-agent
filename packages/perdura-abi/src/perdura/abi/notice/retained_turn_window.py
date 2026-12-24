"""How many prior turns one Step's prompt retains, as a stated mode.

The retained-turn window has always been one non-negative integer, and zero is
already taken: it means "no prior turns at all". There is therefore no spare
integer for "every prior turn", and a very large one would be a value
impersonating a mode. This module gives the window named modes instead, so
`unbounded` is something a configuration can state rather than something a
number can only approximate.

`JUMPING` is the ordinary retrievable-history mode: a floor holds still until the retained span exceeds
a ceiling, and then jumps so that exactly `bound` prior Steps remain
(`advance`). `bound`, `ceiling` and `floor` are recorded as fields on each
surface that carries a window -- the resolved prompt policy, the Step
admission Command, and the durable `step.started` fact -- because the bound
and ceiling are settings values and the floor is the one fact that must never
be recomputed from the Step index alone: a budget jump, a last-resort
floor advance, and a settings change mid-Job all move it for reasons the index
does not know. `BOUNDED` counts retained turns when the context remedy's last
resort narrows an otherwise unbounded prompt. Its position-based selection remains distinct
from a jumping window's Step-index floor, including in sparse histories.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class RetainedTurnWindowMode(StrEnum):
    """Whether the retained-turn window states a bound at all, and how."""

    BOUNDED = "bounded"
    UNBOUNDED = "unbounded"
    # A floor that holds until the retained span exceeds a ceiling, then
    # jumps to leave exactly `bound` prior Steps (WINDOW-JUMP-001). The one
    # mode used for a run that reads its past back.
    JUMPING = "jumping"


@runtime_checkable
class _StepIndexed(Protocol):
    """What `retain()` needs from an item to apply a jumping window to it.

    A structural, runtime-checked requirement rather than a generic bound on
    `retain()` itself: the bounded and unbounded modes apply to any ordered
    sequence, and narrowing the whole method's type parameter to this
    protocol would wrongly require every one of those callers' items to carry
    a Step index too.
    """

    @property
    def step_index(self) -> int: ...


class RetainedTurnWindow(BaseModel):
    """The exact retained-turn window one Step's prompt assembly ran under."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: RetainedTurnWindowMode
    # The number of most recent prior turns a bounded or jumping window keeps
    # at minimum. Present exactly when the mode is bounded or jumping: an
    # unbounded window retains every prior turn, so there is no count for it
    # to hold and `None` is the only honest value.
    bound: int | None = Field(default=None, ge=0)
    # Jumping-only: the retained span's upper limit before the floor jumps.
    ceiling: int | None = Field(default=None, ge=0)
    # Jumping-only: the Step index at or above which a turn is retained. The
    # one field that is always recorded, never recomputed from the Step index
    # alone (WINDOW-JUMP-001).
    floor: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _fields_state_the_mode(self) -> Self:
        if self.mode is RetainedTurnWindowMode.JUMPING:
            if self.bound is None or self.ceiling is None or self.floor is None:
                raise ValueError(
                    "RetainedTurnWindow: a jumping window requires a bound, a "
                    f"ceiling and a floor; bound={self.bound!r} "
                    f"ceiling={self.ceiling!r} floor={self.floor!r}"
                )
            if self.ceiling < self.bound:
                raise ValueError(
                    "RetainedTurnWindow: a jumping window's ceiling must be at "
                    f"least its bound; bound={self.bound} ceiling={self.ceiling}"
                )
            return self
        if self.ceiling is not None or self.floor is not None:
            raise ValueError(
                "RetainedTurnWindow: ceiling and floor are exclusive to a "
                f"jumping window; mode={self.mode.value!r} "
                f"ceiling={self.ceiling!r} floor={self.floor!r}"
            )
        bounded = self.mode is RetainedTurnWindowMode.BOUNDED
        if bounded == (self.bound is not None):
            return self
        raise ValueError(
            "RetainedTurnWindow: a bounded window requires a bound and an "
            f"unbounded window forbids one; mode={self.mode.value!r} "
            f"bound={self.bound!r}"
        )

    @classmethod
    def bounded(cls, turns: int) -> Self:
        """The window that retains the ``turns`` most recent prior turns.

        The context remedy's last resort uses this counted mode to narrow an
        otherwise unbounded prompt without inventing a Step-index floor.
        """

        return cls(mode=RetainedTurnWindowMode.BOUNDED, bound=turns)

    @classmethod
    def unbounded(cls) -> Self:
        """The window that retains every prior turn the Task has."""

        return cls(mode=RetainedTurnWindowMode.UNBOUNDED)

    @property
    def is_unbounded(self) -> bool:
        """Whether nothing ever leaves this window."""

        return self.mode is RetainedTurnWindowMode.UNBOUNDED

    def retain[ItemT](self, prior: tuple[ItemT, ...]) -> tuple[ItemT, ...]:
        """The suffix of ``prior`` this window keeps, oldest first.

        The one place a window is applied to a sequence. A bound of zero keeps
        nothing, which `prior[-0:]` would not express. A jumping window keeps
        every item whose own `step_index` is at or above the floor, which is
        why its items must carry one (`_StepIndexed`) -- unlike the bounded
        and unbounded modes, which slice by position alone.
        """

        if self.is_unbounded:
            return prior
        if self.mode is RetainedTurnWindowMode.JUMPING:
            floor = self.floor or 0
            return tuple(item for item in prior if _at_or_above(item, floor))
        if self.bound == 0:
            return ()
        return prior[-(self.bound or 0) :]

    def evicted_before(self, current_step_index: int) -> int | None:
        """The Step index this window has already evicted everything below.

        ``None`` when the window never evicts anything, which is what makes an
        unbounded window's Code History stay empty rather than making its
        eviction cursor an arbitrarily small number. A jumping window answers
        its own recorded floor directly rather than recomputing one from
        ``current_step_index`` and the bound, which is exactly the divergence
        this mode exists to close.
        """

        if self.is_unbounded:
            return None
        if self.mode is RetainedTurnWindowMode.JUMPING:
            return self.floor
        return current_step_index - (self.bound or 0)


def _at_or_above(item: object, floor: int) -> bool:
    if not isinstance(item, _StepIndexed):
        raise ValueError(
            "RetainedTurnWindow.retain: a jumping window requires items "
            f"carrying step_index; actual_type={type(item).__name__}"
        )
    return int(item.step_index) >= floor


__all__ = [
    "RetainedTurnWindow",
    "RetainedTurnWindowMode",
]
