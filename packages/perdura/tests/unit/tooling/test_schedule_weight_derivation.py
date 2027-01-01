"""Weights are derived for the unit a test is scheduled in, not for its name."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.perdura_development.scripts.validation.schedule_weights import derive_weights

_DECLARED = """
import pytest

_NAMED = "by-constant"
_WRITES = pytest.param(1, id="may-write", marks=pytest.mark.xdist_group("writers"))

@pytest.mark.xdist_group("shared")
def test_first(): ...

@pytest.mark.xdist_group("shared")
async def test_second(): ...

@pytest.mark.xdist_group(_NAMED)
def test_constant(): ...

@pytest.mark.parametrize("mode", (_WRITES, pytest.param(2, id="may-read")))
def test_mode(mode): ...

def test_alone(): ...

@pytest.mark.xdist_group("in-class")
class TestTogether:
    def test_member(self): ...

    @pytest.mark.xdist_group("also")
    def test_both(self): ...
"""
_WHOLE_MODULE = """
import pytest

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("whole-module")]

def test_one(): ...

def test_two(): ...
"""


def _sources(root: Path) -> None:
    (root / "test_declared.py").write_text(_DECLARED, encoding="utf-8")
    (root / "test_whole.py").write_text(_WHOLE_MODULE, encoding="utf-8")


def test_the_time_of_a_group_is_summed_under_its_name(tmp_path: Path) -> None:
    _sources(tmp_path)
    report = """
============ slowest durations ============
20.00s call     test_declared.py::test_first
5.00s setup    test_declared.py::test_first
7.00s call     test_declared.py::test_second[asyncio]
11.00s call     test_declared.py::test_constant
12.00s call     test_declared.py::test_mode[asyncio-may-write]
13.00s call     test_declared.py::test_mode[asyncio-may-read]
14.00s call     test_declared.py::test_alone[a@b]
15.00s call     test_declared.py::TestTogether::test_member
16.00s call     test_declared.py::TestTogether::test_both
8.00s call     test_whole.py::test_one
9.00s teardown test_whole.py::test_two
0.10s ???      test_declared.py::test_first@shared
3 passed in 1.00s
"""

    assert derive_weights(report, tmp_path) == {
        "shared": 32,
        "by-constant": 11,
        "writers": 12,
        "test_declared.py::test_mode[asyncio-may-read]": 13,
        "test_declared.py::test_alone[a@b]": 14,
        "in-class": 15,
        "also_in-class": 16,
        "whole-module": 17,
    }


def test_a_unit_below_the_threshold_is_left_out(tmp_path: Path) -> None:
    _sources(tmp_path)
    report = "9.00s call     test_declared.py::test_alone\n"

    assert derive_weights(report, tmp_path) == {}


@pytest.mark.parametrize(
    ("declaration", "cause"),
    (
        ('@pytest.mark.xdist_group("a" + "b")\ndef test_one(): ...', "unresolved"),
        (
            '_MARK = pytest.mark.xdist_group("a")\n@_MARK\ndef test_one(): ...',
            "unread declaration",
        ),
    ),
)
def test_a_group_that_cannot_be_read_is_refused(
    tmp_path: Path, declaration: str, cause: str
) -> None:
    (tmp_path / "test_other.py").write_text(
        f"import pytest\n{declaration}\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match=rf"{cause}.*test_other\.py:2"):
        derive_weights("12.00s call     test_other.py::test_one\n", tmp_path)


def test_a_report_of_other_sources_is_refused(tmp_path: Path) -> None:
    _sources(tmp_path)

    with pytest.raises(ValueError, match=r"test_declared\.py::test_gone"):
        derive_weights("12.00s call     test_declared.py::test_gone\n", tmp_path)
