"""A command that is not a Host stops holding the process startup pause at once."""

from __future__ import annotations

import gc
from collections.abc import Iterator
from pathlib import Path

import pytest
from perdura import __main__ as cli_entrypoint


@pytest.fixture(autouse=True)
def restore_collection() -> Iterator[None]:
    enabled = gc.isenabled()
    yield
    if enabled:
        gc.enable()


def test_an_offline_command_runs_with_collection_enabled(tmp_path: Path) -> None:
    gc.enable()

    exit_code = cli_entrypoint.main(["--instance", str(tmp_path), "status", "--help"])

    assert exit_code == 0
    assert gc.isenabled()


def test_a_refused_invocation_still_resumes_collection() -> None:
    gc.enable()

    cli_entrypoint.main(["no-such-command"])

    assert gc.isenabled()
