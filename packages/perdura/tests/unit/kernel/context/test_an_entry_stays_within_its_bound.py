"""One place builds the entries of a context and keeps each within its bound."""

from __future__ import annotations

import pytest
from perdura.kernel.context.entry_text import entry_showing

pytestmark = pytest.mark.contract_family("runtime.execution")


def test_what_fits_is_shown_as_it_is() -> None:
    entry = entry_showing("e", "work", "goal ", "x" * 95, sources=("w_1",), limit=100)

    assert entry.text == "goal " + "x" * 95
    assert entry.sources == ("w_1",)


@pytest.mark.parametrize("lengths", [(5000,), (5000, 5000), (300, 5000, 9000)])
def test_long_parts_share_what_the_short_ones_leave(lengths: tuple[int, ...]) -> None:
    long = [chr(ord("A") + index) * length for index, length in enumerate(lengths)]
    parts = [part for value in long for part in ("\n  head: ", value)]
    limit = 2000

    text = entry_showing("e", "work", *parts, sources=("w_1",), limit=limit).text

    assert limit * 0.8 < len(text) <= limit
    assert text.count("\n  head: ") == len(long)
    for value in long:
        if value in text:
            continue
        shown = text.count(value[0])
        assert shown >= 300
        assert f"{len(value) - shown:,} characters omitted" in text.replace(
            f"{len(value) - shown} ", f"{len(value) - shown:,} "
        )
    assert "await me.history(refs=['w_1'])" in text
