from __future__ import annotations

from types import SimpleNamespace

import pytest
from perdura.abi.tool.bounds import DeclaredBound, fill_bounds


def test_fill_bounds_substitutes_the_owner_at_call_time() -> None:
    module = SimpleNamespace(limit=4)
    bound = DeclaredBound("chars", module, "limit")

    filled = fill_bounds(("keep ${chars}",), (bound,), owner="test")

    assert filled == ("keep 4",)
    module.limit = 11
    filled_again = fill_bounds(("keep ${chars}",), (bound,), owner="test")
    assert filled_again == ("keep 11",)


def test_an_undeclared_placeholder_is_refused() -> None:
    with pytest.raises(ValueError, match="undeclared"):
        fill_bounds(("${a_bound_nobody_declared}",), (), owner="test")


def test_a_declared_bound_no_text_states_is_refused() -> None:
    bound = DeclaredBound("chars", SimpleNamespace(limit=4), "limit")
    with pytest.raises(ValueError, match="unused"):
        fill_bounds(("A text that states no bound.",), (bound,), owner="test")


def test_a_malformed_placeholder_is_refused() -> None:
    with pytest.raises(ValueError, match="malformed"):
        fill_bounds(("${bad placeholder}",), (), owner="test")
