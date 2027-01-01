"""What a process holds under a test's path never reaches a later test."""

from pathlib import Path

import pytest

_SEEN: set[Path] = set()


@pytest.mark.xdist_group("each_test_has_a_path_of_its_own")
@pytest.mark.parametrize("case", ("first", "second"))
def test_a_later_test_of_the_same_name_gets_another_path(
    tmp_path: Path, case: str
) -> None:
    assert tmp_path not in _SEEN, case
    _SEEN.add(tmp_path)
