"""Own a real child whose exit begins only after its identity is captured."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace

import anyio
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
)

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment


@dataclass(frozen=True)
class ControlledChildProcess:
    process: asyncio.subprocess.Process
    identity: ProcessIdentity
    original_wait: Callable[[], Awaitable[int]]

    async def release(self) -> int:
        stdin = self.process.stdin
        if stdin is None:
            raise RuntimeError("Controlled child requires a stdin pipe")
        stdin.close()
        return await asyncio.wait_for(
            self.original_wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )


def earlier_process(identity: ProcessIdentity) -> ProcessIdentity:
    """Name the process that held this pid before a reuse."""
    ticks = identity.start_ticks
    return replace(
        identity,
        create_time=identity.create_time - 1.0,
        start_ticks=None if ticks is None else ticks - 1,
    )


@contextlib.asynccontextmanager
async def controlled_child_process() -> AsyncIterator[ControlledChildProcess]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; print('ready', flush=True); sys.stdin.buffer.read()",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env=subprocess_environment(),
    )
    original_wait = process.wait
    try:
        if process.stdout is None:
            raise RuntimeError("Controlled child requires a stdout pipe")
        ready = await asyncio.wait_for(
            process.stdout.readline(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        if ready != b"ready\n":
            raise AssertionError(
                f"Controlled child failed to acknowledge start: {ready!r}"
            )
        identity = capture_process_identity(process.pid)
        if identity is None:
            raise AssertionError("The held child's live identity could not be captured")
        yield ControlledChildProcess(process, identity, original_wait)
    finally:
        with anyio.CancelScope(shield=True):
            if process.stdin is not None:
                process.stdin.close()
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            await asyncio.wait_for(
                original_wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            if process.stdin is not None:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    await process.stdin.wait_closed()
