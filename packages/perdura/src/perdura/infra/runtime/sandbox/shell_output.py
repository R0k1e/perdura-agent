"""What one shell command has written so far, per stream and in arrival order."""

from __future__ import annotations

from dataclasses import replace

from perdura.abi.tool.results import ShellOutputRun, ShellStream


class LineSplitter:
    """Cut one stream's bytes into lines, keeping the line still being written.

    A line of any length is kept whole. Each chunk is searched once, so a line
    that arrives in many chunks costs its own length and no more.
    """

    def __init__(self) -> None:
        self._open: list[bytes] = []
        self._open_bytes = 0

    def feed(self, chunk: bytes, *, line_limit: int | None = None) -> list[bytes]:
        """The lines `chunk` completed, in order, without their newline."""

        first, *rest = chunk.split(b"\n")
        self._append(first, line_limit)
        if not rest:
            return []
        completed = self.take_open_line()
        self._append(rest.pop(), line_limit)
        if line_limit is not None:
            rest = [line[:line_limit] for line in rest]
        return [completed, *rest]

    def _append(self, chunk: bytes, limit: int | None) -> None:
        if limit is not None:
            chunk = chunk[: max(0, limit - self._open_bytes)]
        if chunk:
            self._open.append(chunk)
            self._open_bytes += len(chunk)

    @property
    def open_line(self) -> bytes:
        """What has been written since the last newline."""

        if len(self._open) > 1:
            self._open = [b"".join(self._open)]
        return self._open[0] if self._open else b""

    def take_open_line(self) -> bytes:
        taken = self.open_line
        self._open = []
        self._open_bytes = 0
        return taken


class ShellOutputCapture:
    """The lines one command wrote to each stream and the order they arrived in."""

    def __init__(self, byte_limit: int | None = None) -> None:
        self._byte_limit = byte_limit
        self._bytes: dict[ShellStream, int] = {}
        self.stdout_overflowed = False
        self._lines: dict[ShellStream, list[str]] = {
            ShellStream.STDOUT: [],
            ShellStream.STDERR: [],
        }
        self._order: list[ShellOutputRun] = []

    def add(self, stream: ShellStream, line: str, at: float) -> None:
        """Record one line `stream` completed, read at Host time `at`."""

        if self._byte_limit is not None:
            used = self._bytes.get(stream, 0)
            available = self._byte_limit - used - bool(self._lines[stream])
            encoded = line.encode()
            if len(encoded) > available:
                if stream is ShellStream.STDOUT:
                    self.stdout_overflowed = True
                if available <= 0:
                    return
                line = encoded[:available].decode(errors="ignore")
                self._bytes[stream] = self._byte_limit
            else:
                self._bytes[stream] = self._byte_limit - available + len(encoded)
        self._lines[stream].append(line)
        last = self._order[-1] if self._order else None
        # A clock that steps back does not reorder what already arrived.
        arrived = at if last is None else max(at, last.at)
        if last is not None and last.stream is stream and last.at == arrived:
            self._order[-1] = replace(last, lines=last.lines + 1)
            return
        self._order.append(ShellOutputRun(stream=stream, lines=1, at=arrived))

    def lines(self, stream: ShellStream) -> list[str]:
        return self._lines[stream]

    @property
    def order(self) -> tuple[ShellOutputRun, ...]:
        return tuple(self._order)

    def trim_trailing_blank_lines(self) -> None:
        """Drop the blank lines each stream ends with, and their place in the order."""

        for stream, lines in self._lines.items():
            blank = 0
            while blank < len(lines) and lines[-1 - blank] == "":
                blank += 1
            if blank == 0:
                continue
            del lines[len(lines) - blank :]
            self._forget_last(stream, blank)

    def _forget_last(self, stream: ShellStream, count: int) -> None:
        remaining = count
        index = len(self._order) - 1
        while remaining > 0 and index >= 0:
            run = self._order[index]
            if run.stream is stream:
                taken = min(run.lines, remaining)
                remaining -= taken
                if taken == run.lines:
                    del self._order[index]
                else:
                    self._order[index] = replace(run, lines=run.lines - taken)
            index -= 1


__all__ = ["LineSplitter", "ShellOutputCapture"]
