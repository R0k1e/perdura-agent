"""Set an instance's persisted settings through the public `settings set` CLI."""

from __future__ import annotations

import sys
from pathlib import Path

import anyio

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment


async def set_instance_settings(store_root: Path, arguments: tuple[str, ...]) -> None:
    """Run `perdura --instance <store_root> settings set <arguments>`."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        completed = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "--instance",
                str(store_root),
                "settings",
                "set",
                *arguments,
            ],
            env=subprocess_environment(),
            check=False,
        )
    assert completed.returncode == 0, completed.stderr.decode("utf-8")


__all__ = ["set_instance_settings"]
