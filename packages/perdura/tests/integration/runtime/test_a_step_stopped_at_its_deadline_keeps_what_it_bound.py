"""The stop the runtime raises into code is not an exception code can catch.

A bare `except Exception` in Agent code cannot swallow it.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.sandbox import StepDeadlineExceeded

pytestmark = pytest.mark.contract_family("runtime.sandbox")


def test_the_stop_is_not_an_exception_subclass() -> None:
    assert not issubclass(StepDeadlineExceeded, Exception)
    assert issubclass(StepDeadlineExceeded, BaseException)
