from __future__ import annotations

import ast

from perdura.abi.execution.long_text import LongTextMarker, LongTextMarkerBody
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.kernel.execution.agent_prompt_mailbox_fold import (
    mailbox_gist_characters,
    render_gist,
)
from perdura.primitive.text import (
    MAILBOX_ITEM_TEXT_CHAR_LIMIT,
    NOT_RECOVERABLE,
    OBSERVATION_TEXT_CHAR_LIMIT,
    Keep,
    RecoveryKind,
    fold_text,
    read_omission,
)


def _marker() -> LongTextMarker:
    text = "x" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    display = fold_text(
        text,
        limit=MAILBOX_ITEM_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=NOT_RECOVERABLE,
    )
    return LongTextMarker(
        long_text=LongTextMarkerBody(
            ref=PythonValueRef(python_value_id=PythonValueId("d" * 64)),
            total_characters=display.total_characters,
            display=display.text,
        )
    )


def test_a_marker_gist_uses_its_display_without_folding_again() -> None:
    marker = _marker()
    payload = marker.model_dump(mode="json")
    first = render_gist(payload, coordinate="me.mailbox[0][0]")
    second = render_gist(payload, coordinate="me.mailbox[0][0]")

    assert first == second
    assert mailbox_gist_characters(payload) == marker.long_text.total_characters
    assert len(marker.long_text.display) > MAILBOX_ITEM_TEXT_CHAR_LIMIT
    excerpt = ast.literal_eval(first.line.removeprefix("gist_excerpt = "))
    shown = tuple(
        parsed
        for line in first.guide
        if (parsed := read_omission(line.removeprefix("# "))) is not None
    )
    assert len(shown) == 1
    assert shown[0].recovery is RecoveryKind.PLACE
    assert shown[0].target == "me.mailbox[0][0].gist"
    assert excerpt.startswith("x" * (MAILBOX_ITEM_TEXT_CHAR_LIMIT // 2))


def test_two_observations_of_the_same_nested_marker_render_equal() -> None:
    marker = _marker()
    payload = {
        "stdout": marker.model_dump(mode="json"),
        "exit_code": 0,
    }
    first = render_gist(payload, coordinate="me.mailbox[1][0]")
    second = render_gist(payload, coordinate="me.mailbox[1][0]")

    assert first == second
    assert mailbox_gist_characters(payload) > MAILBOX_ITEM_TEXT_CHAR_LIMIT
