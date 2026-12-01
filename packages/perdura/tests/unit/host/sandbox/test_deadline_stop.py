"""Where the compute deadline may be raised into running code."""

from __future__ import annotations

import inspect
import types
from collections.abc import Callable
from pathlib import Path

import perdura
import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox.deadline_stop import (
    AGENT_CODE_FILENAME,
    FrameOwner,
    nearest_frame_owner,
)

_RUNTIME_FILE = str(Path(next(iter(perdura.__path__))).resolve() / "somewhere.py")
_LIBRARY_FILE = "/site-packages/library/module.py"
_FILES = {
    FrameOwner.AGENT: AGENT_CODE_FILENAME,
    FrameOwner.RUNTIME: _RUNTIME_FILE,
    FrameOwner.NOBODY: _LIBRARY_FILE,
}
_FrameSource = Callable[[], types.FrameType]


def _caller(filename: str) -> Callable[[_FrameSource], types.FrameType]:
    """A function compiled under *filename* that calls what it is given."""

    namespace: dict[str, Callable[[_FrameSource], types.FrameType]] = {}
    exec(  # noqa: S102 - the test builds frames under chosen file names
        compile("def call(inner):\n    return inner()\n", filename, "exec"),
        namespace,
    )
    return namespace["call"]


def _chain(
    call: Callable[[_FrameSource], types.FrameType], inner: _FrameSource
) -> _FrameSource:
    return lambda: call(inner)


def _innermost_frame(owners: tuple[FrameOwner, ...]) -> types.FrameType:
    """The innermost frame of a stack whose frames, outermost first, are *owners*."""

    def innermost() -> types.FrameType:
        frame = inspect.currentframe()
        if frame is None or frame.f_back is None:
            raise RuntimeError("the interpreter did not provide its caller frame")
        return frame.f_back

    step: _FrameSource = innermost
    for owner in reversed(owners):
        step = _chain(_caller(_FILES[owner]), step)
    return step()


def _expected(owners: tuple[FrameOwner, ...]) -> FrameOwner:
    for owner in reversed(owners):
        if owner is not FrameOwner.NOBODY:
            return owner
    raise AssertionError("every case is anchored by a runtime frame")


@given(st.lists(st.sampled_from(tuple(FrameOwner)), min_size=1, max_size=6).map(tuple))
def test_the_nearest_frame_that_is_not_library_code_decides(
    owners: tuple[FrameOwner, ...],
) -> None:
    # A leading runtime frame anchors each case, so the answer never depends on
    # the frames of the test runner that enclose it.
    anchored = (FrameOwner.RUNTIME, *owners)

    assert nearest_frame_owner(_innermost_frame(anchored)) is _expected(anchored)


@pytest.mark.parametrize(
    ("owners", "owner"),
    [
        ((FrameOwner.RUNTIME, FrameOwner.AGENT), FrameOwner.AGENT),
        ((FrameOwner.RUNTIME, FrameOwner.AGENT, FrameOwner.NOBODY), FrameOwner.AGENT),
        ((FrameOwner.AGENT, FrameOwner.RUNTIME), FrameOwner.RUNTIME),
        (
            (FrameOwner.AGENT, FrameOwner.RUNTIME, FrameOwner.NOBODY),
            FrameOwner.RUNTIME,
        ),
    ],
)
def test_library_code_takes_the_owner_of_what_called_it(
    owners: tuple[FrameOwner, ...], owner: FrameOwner
) -> None:
    assert nearest_frame_owner(_innermost_frame(owners)) is owner


def test_no_frame_belongs_to_nobody() -> None:
    assert nearest_frame_owner(None) is FrameOwner.NOBODY
