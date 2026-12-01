"""A start whose PATH has no uv is refused in one line and a failing exit."""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import host_subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("cli.public")


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The arguments are a fixed public start command over an already prepared runtime; the scenario removes uv from PATH, not dependencies.",
)
async def test_a_start_without_uv_on_path_is_refused_in_one_line(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    without_uv = tmp_path / "bin-without-uv"
    without_uv.mkdir()

    completed = await anyio.run_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "--instance",
            str(instance),
            "start",
            "--no-open",
        ],
        env=host_subprocess_environment(
            PATH=str(without_uv), PERDURA_INSTANCE_DIR=str(instance)
        ),
        check=False,
    )

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert len(stderr.strip().splitlines()) == 1, stderr
