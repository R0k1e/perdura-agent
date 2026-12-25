"""Agent code and its Host have no shared memory that either can open by name.

On macOS the boundary admits no POSIX segment at all; on Linux a sandbox has a
`/dev/shm` of its own. The code also tries the name prefix a sandbox once held
a grant for.
"""

from __future__ import annotations

import secrets
import shutil
import sys
from contextlib import ExitStack
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    prepared_constructor_problem,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_ATTEMPTS = """\
import os
from multiprocessing.shared_memory import SharedMemory


def attempt(name, create):
    try:
        segment = SharedMemory(name=name, create=create, size=4, track=False)
    except (OSError, ValueError) as error:
        return type(error).__name__
    segment.buf[:4] = b"code"
    segment.close()
    return "opened"


granted = os.environ.get("PERDURA_BLOB_NAMESPACE", "A" * 22) + "_{suffix}"
report = {{
    "granted": granted,
    "host_segment": attempt("{host}", False),
    "own_segment": attempt("{own}", True),
    "granted_segment": attempt(granted, True),
}}"""


@pytest.mark.anyio
async def test_code_and_host_cannot_open_each_others_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "linux" and (
        shutil.which("bwrap") is None or prepared_constructor_problem() is not None
    ):
        pytest.skip("This Host is not prepared for the Linux sandbox")
    host_name, own_name = (f"probe_{secrets.token_hex(6)}" for _ in range(2))
    segment = SharedMemory(name=host_name, create=True, size=4, track=False)
    with ExitStack() as release:
        release.callback(segment.unlink)
        release.callback(segment.close)
        segment.buf[:4] = b"host"
        async with scripted_agent_host(
            store_root=tmp_path / "instance",
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Trying shared memory.",
                    _ATTEMPTS.format(
                        host=host_name, own=own_name, suffix=secrets.token_hex(3)
                    ),
                ),
                execute_python_turn("Returning.", return_expression("report")),
            ),
        ) as (client, _inference):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                run = await execute_agent_program(client, "try shared memory")
            report = run.output
            assert isinstance(report, dict), report
            assert report["host_segment"] != "opened", report
            assert bytes(segment.buf[:4]) == b"host"
            for name in (own_name, str(report["granted"])):
                with pytest.raises(FileNotFoundError):
                    SharedMemory(name=name, track=False)
            if sys.platform == "darwin":
                assert report["own_segment"] == "PermissionError", report
                assert report["granted_segment"] == "PermissionError", report
