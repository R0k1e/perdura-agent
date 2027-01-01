"""A WorkItem result is checked for its shape and size, not for what it says."""

from __future__ import annotations

import pytest
from perdura.kernel.context.work.returns import (
    WORK_RETURN_MAX_BYTES,
    WorkReturnRefused,
    check_work_return,
)

_RETURNS = {
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
}


@pytest.mark.parametrize("title", ("TODO", "...", "<root>", "lorem ipsum"))
def test_filler_text_of_the_declared_shape_is_accepted(title: str) -> None:
    check_work_return({"title": title}, _RETURNS)


@pytest.mark.parametrize(
    "value",
    ({"title": 3}, {}, {"title": "x" * WORK_RETURN_MAX_BYTES}),
    ids=("wrong-type", "missing", "oversized"),
)
def test_a_value_outside_the_shape_or_bound_is_refused(value: object) -> None:
    with pytest.raises(WorkReturnRefused):
        check_work_return(value, _RETURNS)
