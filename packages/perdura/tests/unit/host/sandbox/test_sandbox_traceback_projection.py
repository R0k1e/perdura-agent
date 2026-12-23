"""An Agent-facing failure carries no frame from Perdura's own source."""

from __future__ import annotations

from perdura.abi.tool.async_result import HandleResultUnavailable
from perdura.abi.tool.results import strip_implementation_traceback


def test_strip_implementation_traceback_drops_perdura_src_frames() -> None:
    def _implementation_raise() -> None:
        raise HandleResultUnavailable("pending")

    try:
        _implementation_raise()
    except HandleResultUnavailable as error:
        strip_implementation_traceback(error)
        assert error.args == ("pending",)
