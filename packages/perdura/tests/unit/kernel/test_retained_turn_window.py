"""`unbounded` is a mode the window states, not a number that stands in for one.

Zero is already taken -- it retains no prior turn at all -- so these fix the
two behaviours that separate the modes: what each retains, and what each
evicts. The second is the one the ladder depends on, because a Step enters
Code History exactly when it leaves this window.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from perdura.abi.notice.agent_context import AgentPromptWindowPolicy
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from pydantic import ValidationError

_TURNS = ("a", "b", "c", "d")


@dataclass(frozen=True)
class _Turn:
    """The minimal `_StepSeqed` shape a jumping window's `retain()` needs."""

    step_index: int


_INDEXED_TURNS = tuple(_Turn(index) for index in range(5))


def test_a_bounded_window_retains_its_newest_turns() -> None:
    assert RetainedTurnWindow.bounded(2).retain(_TURNS) == ("c", "d")


def test_a_bounded_window_of_zero_retains_nothing() -> None:
    assert RetainedTurnWindow.bounded(0).retain(_TURNS) == ()


def test_an_unbounded_window_retains_every_turn() -> None:
    assert RetainedTurnWindow.unbounded().retain(_TURNS) == _TURNS


def test_a_bounded_window_evicts_everything_below_its_bound() -> None:
    assert RetainedTurnWindow.bounded(3).evicted_before(10) == 7


def test_an_unbounded_window_evicts_nothing_rather_than_a_small_index() -> None:
    assert RetainedTurnWindow.unbounded().evicted_before(10) is None


def test_a_window_cannot_state_a_mode_its_bound_contradicts() -> None:
    with pytest.raises(ValidationError, match="bounded window requires a bound"):
        RetainedTurnWindow(mode=RetainedTurnWindowMode.UNBOUNDED, bound=10)
    with pytest.raises(ValidationError, match="bounded window requires a bound"):
        RetainedTurnWindow(mode=RetainedTurnWindowMode.BOUNDED)


def test_a_jumping_window_requires_bound_ceiling_and_floor() -> None:
    with pytest.raises(ValidationError, match="requires a bound, a ceiling"):
        RetainedTurnWindow(mode=RetainedTurnWindowMode.JUMPING, bound=10)
    with pytest.raises(ValidationError, match="ceiling and floor are exclusive"):
        RetainedTurnWindow(mode=RetainedTurnWindowMode.UNBOUNDED, ceiling=5, floor=0)


def test_a_jumping_window_s_ceiling_cannot_be_below_its_bound() -> None:
    with pytest.raises(ValidationError, match="ceiling must be at least its bound"):
        RetainedTurnWindow(
            mode=RetainedTurnWindowMode.JUMPING, bound=12, ceiling=8, floor=0
        )


def test_a_jumping_window_retains_turns_at_or_above_its_floor() -> None:
    window = RetainedTurnWindow(
        mode=RetainedTurnWindowMode.JUMPING, bound=10, ceiling=30, floor=2
    )

    assert window.retain(_INDEXED_TURNS) == _INDEXED_TURNS[2:]


def test_a_jumping_window_requires_items_carrying_a_step_index() -> None:
    window = RetainedTurnWindow(
        mode=RetainedTurnWindowMode.JUMPING, bound=10, ceiling=30, floor=0
    )

    with pytest.raises(ValueError, match="carrying step_index"):
        window.retain(_TURNS)


def test_a_jumping_window_evicts_below_its_own_recorded_floor() -> None:
    """The floor is read back, not recomputed from the Step index and bound --
    the one property that closes the recovery-Step divergence (PROMPT-TAIL-005)."""

    window = RetainedTurnWindow(
        mode=RetainedTurnWindowMode.JUMPING, bound=10, ceiling=30, floor=17
    )

    assert window.evicted_before(52) == 17


@pytest.mark.parametrize(
    "window",
    [
        RetainedTurnWindow.bounded(2),
        RetainedTurnWindow.unbounded(),
        RetainedTurnWindow(
            mode=RetainedTurnWindowMode.JUMPING, bound=2, ceiling=4, floor=7
        ),
    ],
)
def test_a_recorded_policy_keeps_its_window_mode_and_sparse_turn_selection(
    window: RetainedTurnWindow,
) -> None:
    prior = (_Turn(0), _Turn(7), _Turn(9))
    policy = AgentPromptWindowPolicy.for_recorded_window(
        window, replay_retained_calls=True
    )

    restored = policy.retained_turn_window()

    assert restored == window
    assert restored.retain(prior) == window.retain(prior)
