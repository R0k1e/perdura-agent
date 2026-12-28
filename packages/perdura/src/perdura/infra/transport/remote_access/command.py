"""Bounded command execution at the Tailscale CLI boundary."""

from __future__ import annotations

import re
import subprocess
from typing import Protocol

import anyio
from anyio.abc import ByteReceiveStream

TAILSCALE_COMMAND_TIMEOUT_SECONDS = 5.0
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


async def run_tailscale_command(
    argv: tuple[str, ...],
    *,
    timeout_seconds: float = TAILSCALE_COMMAND_TIMEOUT_SECONDS,
    raise_on_timeout: bool = False,
) -> tuple[int, str, str]:
    """Run one Tailscale CLI observation or action with bounded cleanup."""

    try:
        process = await anyio.open_process(
            list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    except OSError as exc:
        return 127, "", str(exc)
    if process.stdout is None or process.stderr is None:
        await process.aclose()
        raise ValueError(
            "perdura.infra.transport.remote_access.command.run_tailscale_command: "
            f"tailscale process did not expose output pipes; argv={argv!r}"
        )

    stdout_parts: list[bytes] = []
    stderr_parts: list[bytes] = []
    with anyio.move_on_after(timeout_seconds) as timeout_scope:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(_read_output, process.stdout, stdout_parts)
            task_group.start_soon(_read_output, process.stderr, stderr_parts)
            await process.wait()
    timed_out = timeout_scope.cancel_called
    if timed_out:
        with anyio.CancelScope(shield=True):
            if process.returncode is None:
                process.terminate()
                await process.wait()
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
    await process.aclose()
    stdout = b"".join(stdout_parts).decode("utf-8", errors="replace")
    stderr = b"".join(stderr_parts).decode("utf-8", errors="replace")
    if timed_out:
        timeout_message = f"tailscale command timed out after {timeout_seconds}s"
        combined_stderr = (
            f"{stderr.strip()}\n{timeout_message}"
            if stderr.strip()
            else timeout_message
        )
        if raise_on_timeout:
            raise TimeoutError(combined_stderr)
        return 124, stdout, combined_stderr
    return process.returncode if process.returncode is not None else 1, stdout, stderr


__all__ = [
    "TAILSCALE_COMMAND_TIMEOUT_SECONDS",
    "TailscaleCommandRunner",
    "extract_tailscale_authorization_url",
    "run_tailscale_command",
]
