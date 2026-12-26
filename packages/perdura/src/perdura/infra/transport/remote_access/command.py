"""Bounded command execution at the Tailscale CLI boundary."""

from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Callable
from typing import Protocol

import anyio
from anyio.abc import ByteReceiveStream, Process
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBrokerError
from perdura.infra.process.process_liveness import ProcessIdentity
from perdura.infra.process.protocol import ManagedProcessKind

TAILSCALE_COMMAND_TIMEOUT_SECONDS = 5.0
_STOP_GRACE_SECONDS = 2.0
_TAILSCALE_OUTPUT_DRAIN_TIMEOUT_SECONDS = 0.25
_TAILSCALE_AUTHORIZATION_URL_PATTERN = re.compile(r"https://login\.tailscale\.com/\S+")


class TailscaleCommandRunner(Protocol):
    async def __call__(self, argv: tuple[str, ...]) -> tuple[int, str, str]: ...


def extract_tailscale_authorization_url(text: str) -> str | None:
    match = _TAILSCALE_AUTHORIZATION_URL_PATTERN.search(text)
    if match is None:
        return None
    return match.group(0)


async def _read_output(stream: ByteReceiveStream, target: list[bytes]) -> None:
    try:
        while True:
            target.append(await stream.receive(65536))
    except anyio.EndOfStream:
        return


async def _drain_output(
    stream: ByteReceiveStream,
    target: list[bytes],
    *,
    timeout_seconds: float,
) -> None:
    with anyio.move_on_after(timeout_seconds):
        await _read_output(stream, target)


async def end_process(process: Process) -> bool:
    """Stop a process, then kill it after a grace time; False if it still runs.

    A command started through sudo belongs to root, so this user may neither
    stop nor kill it. The caller then names it instead of waiting for it.
    """

    for request in (process.terminate, process.kill):
        if process.returncode is not None:
            return True
        try:
            request()
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        with anyio.move_on_after(_STOP_GRACE_SECONDS):
            await process.wait()
    return process.returncode is not None


async def run_tailscale_command(
    argv: tuple[str, ...],
    *,
    timeout_seconds: float = TAILSCALE_COMMAND_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run one Tailscale CLI observation or action with bounded cleanup."""

    return await run_limited_command(
        argv, timeout_seconds=timeout_seconds, name="tailscale command"
    )


async def run_owned_tailscale_command(
    argv: tuple[str, ...],
    *,
    registry: ProcessRegistry,
    running: Callable[[ProcessIdentity | None], None],
    timeout_seconds: float = TAILSCALE_COMMAND_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run one command that must not outlive its Host.

    ``running`` hears which process it is, and None once that process is gone.
    """

    try:
        process = await registry.spawn(
            argv,
            kind=ManagedProcessKind.TAILSCALE,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            new_session=True,
        )
    except ProcessBrokerError as error:
        return 127, "", str(error)
    stdout: list[bytes] = []
    stderr: list[bytes] = []
    timed_out = False
    try:
        running(process.identity)
        await process.communicate(
            timeout=timeout_seconds, on_stdout=stdout.append, on_stderr=stderr.append
        )
    except TimeoutError:
        timed_out = True
    finally:
        with anyio.CancelScope(shield=True):
            await process.terminate(grace_s=_STOP_GRACE_SECONDS)
        if not process.is_alive:
            running(None)
    out = b"".join(stdout).decode("utf-8", errors="replace")
    err = b"".join(stderr).decode("utf-8", errors="replace")
    if timed_out:
        limit = f"tailscale command timed out after {timeout_seconds}s"
        return 124, out, f"{err.strip()}\n{limit}".strip()
    return process.returncode if process.returncode is not None else 1, out, err


async def run_limited_command(
    argv: tuple[str, ...], *, timeout_seconds: float, name: str
) -> tuple[int, str, str]:
    """Run one command to its end or to its limit; ``name`` states it in the error."""

    try:
        process = await anyio.open_process(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        return 127, "", str(exc)
    if process.stdout is None or process.stderr is None:
        await process.aclose()
        raise ValueError(
            "perdura.infra.transport.remote_access.command.run_limited_command: "
            f"process did not expose output pipes; argv={argv!r}"
        )

    stdout_parts: list[bytes] = []
    stderr_parts: list[bytes] = []
    try:
        with anyio.move_on_after(timeout_seconds) as timeout_scope:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(_read_output, process.stdout, stdout_parts)
                task_group.start_soon(_read_output, process.stderr, stderr_parts)
                await process.wait()
    except BaseException:
        with anyio.CancelScope(shield=True):
            if await end_process(process):
                await process.aclose()
        raise
    timed_out = timeout_scope.cancel_called
    ended = True
    if timed_out:
        with anyio.CancelScope(shield=True):
            ended = await end_process(process)
            await _drain_output(
                process.stderr,
                stderr_parts,
                timeout_seconds=_TAILSCALE_OUTPUT_DRAIN_TIMEOUT_SECONDS,
            )
            await _drain_output(
                process.stdout,
                stdout_parts,
                timeout_seconds=_TAILSCALE_OUTPUT_DRAIN_TIMEOUT_SECONDS,
            )
    if ended:
        await process.aclose()
    stdout = b"".join(stdout_parts).decode("utf-8", errors="replace")
    stderr = b"".join(stderr_parts).decode("utf-8", errors="replace")
    if timed_out:
        timeout_message = f"{name} timed out after {timeout_seconds}s"
        if not ended:
            timeout_message += (
                f"; it could not be stopped and is still running, pid {process.pid}"
            )
        combined_stderr = (
            f"{stderr.strip()}\n{timeout_message}"
            if stderr.strip()
            else timeout_message
        )
        return 124, stdout, combined_stderr
    return process.returncode if process.returncode is not None else 1, stdout, stderr


__all__ = [
    "TAILSCALE_COMMAND_TIMEOUT_SECONDS",
    "TailscaleCommandRunner",
    "end_process",
    "extract_tailscale_authorization_url",
    "run_limited_command",
    "run_owned_tailscale_command",
    "run_tailscale_command",
]
