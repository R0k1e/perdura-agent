"""Capture the observed absence of dotenv in controlled launch fixtures.

These lifecycle and transport fixtures do not author dotenv input. This check
never reads file bytes: a future fixture that supplies either layer must use
actual prepared capture instead of silently receiving an empty environment.
"""

from pathlib import Path

from perdura.abi.execution.task_environment import CapturedTaskDotenv


def absent_task_dotenv(*, workdir: Path, private_root: Path) -> CapturedTaskDotenv:
    for root in (private_root, workdir):
        path = root / ".env"
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise AssertionError(
            "This launch fixture contains dotenv input and requires prepared capture"
        )
    return CapturedTaskDotenv(job_text=None, task_text=None)
