"""`unbounded` is a mode the window states, not a number that stands in for one.

Zero is already taken -- it retains no prior turn at all -- so these fix the
two behaviours that separate the modes: what each retains, and what each
evicts. The second is the one the ladder depends on, because a Step enters
Code History exactly when it leaves this window.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from perdura.abi.notice.agent_context import AgentPromptWindowPolicy
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.app.ablation_surfaces import (
    channel_history_resolution,
    retained_turn_window,
)
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.communication.queries import ChannelHistoryResolution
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
        RetainedTurnWindow.jumping(bound=12, ceiling=8, floor=0)


def test_a_jumping_window_retains_turns_at_or_above_its_floor() -> None:
    window = RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=2)

    assert window.retain(_INDEXED_TURNS) == _INDEXED_TURNS[2:]


def test_a_jumping_window_requires_items_carrying_a_step_index() -> None:
    window = RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=0)

    with pytest.raises(ValueError, match="carrying step_index"):
        window.retain(_TURNS)


def test_a_jumping_window_evicts_below_its_own_recorded_floor() -> None:
    """The floor is read back, not recomputed from the Step index and bound --
    the one property that closes the recovery-Step divergence (PROMPT-TAIL-005)."""

    window = RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=17)

    assert window.evicted_before(52) == 17


@given(
    bound=st.integers(min_value=1, max_value=100),
    floor=st.integers(min_value=0, max_value=1000),
    slack=st.integers(min_value=0, max_value=100),
)
@example(bound=10, floor=0, slack=20)
@example(bound=10, floor=9, slack=0)
def test_a_jumping_window_holds_through_its_ceiling_and_a_tight_window_slides(
    bound: int, floor: int, slack: int
) -> None:
    window = RetainedTurnWindow.jumping(bound=bound, ceiling=bound + slack, floor=floor)
    assert window.advance(floor + bound + slack).floor == floor
    tight = RetainedTurnWindow.jumping(bound=bound, ceiling=bound, floor=floor)
    assert tight.advance(floor + bound + 1).floor == floor + 1


def test_the_floor_jumps_once_the_ceiling_is_exceeded() -> None:
    window = RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=0)

    advanced = window.advance(31)

    assert advanced == RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=21)


def test_only_a_jumping_window_advances() -> None:
    with pytest.raises(ValueError, match="only a jumping window advances"):
        RetainedTurnWindow.bounded(10).advance(31)
    with pytest.raises(ValueError, match="only a jumping window advances"):
        RetainedTurnWindow.unbounded().advance(31)


def test_jump_to_bound_lands_the_same_place_advance_would_when_exceeded() -> None:
    """`advance`'s own ceiling-exceeded branch is `jump_to_bound`'s landing
    point (APPEND-011): the two must never compute two different answers to
    the same "where does a jump land" question."""

    window = RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=0)

    assert window.jump_to_bound(31) == window.advance(31)


def test_jump_to_bound_jumps_even_when_the_ceiling_is_not_exceeded() -> None:
    """A forced jump (a Maintenance or Compression Step making the following
    admission advance regardless of the ceiling) is `jump_to_bound` called
    directly, bypassing the ceiling-exceeded gate `advance` itself checks."""

    window = RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=0)

    forced = window.jump_to_bound(12)

    assert forced.floor == 2
    assert window.advance(12).floor == 0


def test_jump_to_bound_never_moves_the_floor_backward() -> None:
    window = RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=25)

    forced = window.jump_to_bound(28)

    assert forced.floor == 25


def test_only_a_jumping_window_jumps_to_bound() -> None:
    with pytest.raises(ValueError, match="only a jumping window jumps"):
        RetainedTurnWindow.bounded(10).jump_to_bound(31)
    with pytest.raises(ValueError, match="only a jumping window jumps"):
        RetainedTurnWindow.unbounded().jump_to_bound(31)


@pytest.mark.parametrize(
    "window",
    [
        RetainedTurnWindow.bounded(2),
        RetainedTurnWindow.unbounded(),
        RetainedTurnWindow.jumping(bound=2, ceiling=4, floor=7),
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


def test_the_complete_runtime_keeps_the_configured_bound_and_ceiling() -> None:
    window = retained_turn_window(
        AblationPolicy(),
        observation_window=10,
        observation_window_ceiling=30,
    )

    assert window == RetainedTurnWindow.jumping(bound=10, ceiling=30, floor=0)


@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
def test_only_the_context_bound_decides_whether_the_window_jumps(
    level: AblationLevel,
) -> None:
    policy = AblationPolicy(level=level)
    window = retained_turn_window(
        policy,
        observation_window=2,
        observation_window_ceiling=6,
    )

    if policy.context_bounded:
        assert window == RetainedTurnWindow.jumping(bound=2, ceiling=6, floor=0)
    else:
        assert window.is_unbounded
        assert window.retain(_TURNS) == _TURNS


def test_the_complete_runtime_retrieves_a_channel_s_history() -> None:
    assert (
        channel_history_resolution(AblationPolicy())
        is ChannelHistoryResolution.RETRIEVED
    )


@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
def test_channel_history_is_withdrawn_exactly_without_a_retrievable_past(
    level: AblationLevel,
) -> None:
    """The name stays, and the resolution is withdrawn exactly then.

    A withdrawn page is the retained identity set, not an empty claim that the
    channel posted nothing.
    """

    policy = AblationPolicy(level=level)
    resolution = channel_history_resolution(policy)

    assert (resolution is ChannelHistoryResolution.RETRIEVED) is (
        policy.past_is_retrievable
    )
