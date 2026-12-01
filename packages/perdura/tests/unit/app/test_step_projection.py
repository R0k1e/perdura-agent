"""Pure matrices over the shared recorded Step projection authority."""

from helpers.long_context_history import long_context
from helpers.namespace_snapshots import namespace_snapshot, retained_turn
from hypothesis import given
from hypothesis import strategies as st
from perdura.app.step_projection import prompt_composition_view


@given(
    mailbox=st.text(min_size=1, max_size=40),
    turns=st.lists(
        st.tuples(
            st.text(min_size=1, max_size=40),
            st.one_of(st.none(), st.text(min_size=1, max_size=40)),
        ),
        max_size=5,
    ),
)
def test_control_plane_breakdown_sums_to_the_recorded_block(
    mailbox: str, turns: list[tuple[str, str | None]]
) -> None:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    snapshot = namespace_snapshot(
        observation=None,
        mailbox=mailbox,
        retained=tuple(
            retained_turn(
                "run-0", index, mailbox=previous_mailbox, completion=completion
            )
            for index, (previous_mailbox, completion) in enumerate(turns)
        ),
    )
    composition = prompt_composition_view(state, snapshot, None, operation=None)
    assert composition.retained_turns is not None
    assert composition.current_mailbox_characters is not None
    assert composition.separator_characters is not None
    assert [turn.step_seq for turn in composition.retained_turns] == list(
        range(len(turns))
    )
    assert (
        sum(
            turn.mailbox_characters
            + (0 if turn.completion_characters is None else turn.completion_characters)
            for turn in composition.retained_turns
        )
        + composition.current_mailbox_characters
        + composition.separator_characters
        == composition.control_plane.characters
    )
    for block in (
        composition.static_prompt,
        composition.data_plane,
        composition.control_plane,
    ):
        assert block.character_delta == block.characters
