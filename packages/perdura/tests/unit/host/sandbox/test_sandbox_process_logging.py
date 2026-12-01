from __future__ import annotations

import subprocess
import sys

import pytest
from helpers.subprocess_environment import subprocess_environment

_CHILD_SCRIPT = """
import logging
import sys

from loguru import logger
from perdura.infra.runtime.sandbox.process_logging import (
    configure_sandbox_process_logging,
)

configure_sandbox_process_logging()
logger.debug("child-product-debug")
logger.info("child-product-info")
logging.getLogger("aiosqlite").debug("child-dependency-debug")
logging.getLogger("aiosqlite").warning("child-dependency-warning")
"""


def _child_environment(level: str | None) -> dict[str, str]:
    """The level under test is the only one the child can see."""

    if level is None:
        return subprocess_environment()
    return subprocess_environment(PERDURA_LOG_LEVEL=level)


def _run_child(level: str | None) -> str:
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _CHILD_SCRIPT],
        env=_child_environment(level),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if completed.returncode != 0:
        pytest.fail(f"sandbox logging child failed: {completed.stderr}")
    return completed.stderr


def test_child_without_configuration_admits_only_the_default_level() -> None:
    stderr = _run_child(None)

    assert "child-product-info" in stderr


def test_child_inherits_the_resolved_debug_level() -> None:
    stderr = _run_child("DEBUG")

    assert "child-product-debug" in stderr
    assert "child-product-info" in stderr


@pytest.mark.parametrize("level", [None, "DEBUG"])
def test_child_applies_the_dependency_floor_at_every_product_level(
    level: str | None,
) -> None:
    stderr = _run_child(level)

    assert "child-dependency-warning" in stderr
