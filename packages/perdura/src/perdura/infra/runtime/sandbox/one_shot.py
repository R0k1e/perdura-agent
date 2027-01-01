"""One-shot shell process lifecycle shared by Task and Host launch paths."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Awaitable, Callable

from anyio import CancelScope
from perdura.abi.plugin.host_cli import HostCliProcessPort
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.shell_runtime import ShellCommandOutcomeUnknown
from perdura.abi.tool.results import ShellOutput, ShellResult, ShellStream
from perdura.infra.runtime.sandbox.shell_output import (
    LineSplitter,
    ShellOutputCapture,
)


class ManagedOneShotShellProcess:
    """Adapt one broker-managed process to the Shell one-shot port."""

    def __init__(
        self,
        process: HostCliProcessPort,
        *,
        cleanup: Callable[[], Awaitable[None]] | None = None,
        close_network: Callable[[str], tuple[PermissionRefusal, ...]] | None = None,
    ) -> None:
        self._process = process
        self._cleanup = cleanup
        self._close_network = close_network
        self._network_refusals: tuple[PermissionRefusal, ...] = ()
        self._operation_id: str | None = None
        self._cleaned = False
        self._capture = ShellOutputCapture()
        self._splitters = {stream: LineSplitter() for stream in ShellStream}
        self._final_output: ShellOutput | None = None

    @property
    def network_refusals(self) -> tuple[PermissionRefusal, ...]:
        return self._network_refusals

    def output(self) -> ShellOutput:
        if self._final_output is not None:
            return self._final_output
        return ShellOutput(
            stdout=self._text(ShellStream.STDOUT),
            stderr=self._text(ShellStream.STDERR),
            order=self._capture.order,
        )

    async def result(
        self,
        *,
        stdin_text: str | None,
        timeout: float | None,
        operation_id: str,
    ) -> ShellResult:
        input_data = b"" if stdin_text is None else f"{stdin_text}\n".encode()
        self._operation_id = operation_id
        try:
            output = await self._process.communicate(
                input_data,
                timeout=timeout,
                on_stdout=lambda chunk: self._read(ShellStream.STDOUT, chunk),
                on_stderr=lambda chunk: self._read(ShellStream.STDERR, chunk),
            )
        except TimeoutError:
            await self.cancel()
            so_far = self.output()
            raise subprocess.TimeoutExpired(
                "shell",
                0.0 if timeout is None else timeout,
                output=so_far.stdout,
                stderr=so_far.stderr,
            ) from None
        except BaseException:
            await self.cancel()
            raise
        finally:
            if self._process.returncode is not None:
                self._close_network_invocation(operation_id)
                await self._cleanup_once()
        if output.returncode is None:
            self._close_network_invocation(operation_id)
            await self._cleanup_once()
            raise ShellCommandOutcomeUnknown(
                "the command ended, but its exit status was lost"
            )
        self._close_open_lines()
        result = ShellResult(
            stdout=output.stdout.decode("utf-8", errors="replace"),
            stderr=output.stderr.decode("utf-8", errors="replace"),
            exit_code=output.returncode,
            order=self._capture.order,
        )
        self._final_output = result.output
        return result

    async def cancel(self) -> None:
        try:
            await self._process.hard_kill(wait_timeout=5.0)
        finally:
            try:
                if self._operation_id is not None:
                    self._close_network_invocation(self._operation_id)
            finally:
                await self._cleanup_once()

    def _read(self, stream: ShellStream, chunk: bytes) -> None:
        arrived = time.time()
        for raw_line in self._splitters[stream].feed(chunk):
            self._capture.add(
                stream, raw_line.decode("utf-8", errors="replace"), arrived
            )

    def _text(self, stream: ShellStream) -> str:
        """The stream exactly as written so far: every line and the open one."""

        open_line = self._splitters[stream].open_line.decode("utf-8", errors="replace")
        return "".join(f"{line}\n" for line in self._capture.lines(stream)) + open_line

    def _close_open_lines(self) -> None:
        """Count what each stream ended with, when it did not end in a newline."""

        arrived = time.time()
        for stream, splitter in self._splitters.items():
            open_line = splitter.take_open_line()
            if open_line:
                self._capture.add(
                    stream, open_line.decode("utf-8", errors="replace"), arrived
                )

    def _close_network_invocation(self, operation_id: str) -> None:
        close_network = self._close_network
        if close_network is not None and not self._network_refusals:
            self._network_refusals = close_network(operation_id)

    async def _cleanup_once(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        cleanup = self._cleanup
        if cleanup is not None:
            with CancelScope(shield=True):
                await cleanup()


__all__ = ["ManagedOneShotShellProcess"]
