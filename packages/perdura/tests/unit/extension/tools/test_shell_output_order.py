"""The order a shell result keeps describes exactly the lines it holds."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.tool.results import ShellOutput, ShellOutputRun, ShellStream
from perdura.infra.runtime.sandbox.shell_output import (
    LineSplitter,
    ShellOutputCapture,
)
from perdura.plugins.builtin.shell.output import (
    committed_order,
    ordered_lines,
    recorded_order,
    redacted_output,
    shell_output_lines,
)

_MARK = "[masked]"
_SECRET = "top\nsecret\nvalue"  # pragma: allowlist secret

_STREAMS = st.sampled_from(list(ShellStream))
# Lines over a small alphabet, so a secret built from the same letters turns
# up split across lines and streams often enough to matter.
_LINES = st.text(alphabet="tops ecr", max_size=6)
_ARRIVALS = st.lists(st.tuples(_STREAMS, _LINES), max_size=30)


def _captured(arrivals: list[tuple[ShellStream, str]]) -> ShellOutput:
    capture = ShellOutputCapture()
    for position, (stream, line) in enumerate(arrivals):
        capture.add(stream, line, float(position // 3))
    return ShellOutput(
        stdout="".join(f"{line}\n" for line in capture.lines(ShellStream.STDOUT)),
        stderr="".join(f"{line}\n" for line in capture.lines(ShellStream.STDERR)),
        order=capture.order,
    )


@given(_ARRIVALS)
def test_the_order_replays_every_line_as_it_arrived(
    arrivals: list[tuple[ShellStream, str]],
) -> None:
    replayed = ordered_lines(_captured(arrivals))

    assert [(stream, line) for stream, line, _at in replayed] == arrivals
    times = [at for _stream, _line, at in replayed]
    assert times == sorted(times)


@given(_ARRIVALS, st.integers(min_value=0, max_value=30))
def test_masking_a_secret_that_spans_lines_keeps_the_order_exact(
    arrivals: list[tuple[ShellStream, str]],
    secret_at: int,
) -> None:
    echoed = [(ShellStream.STDOUT, part) for part in _SECRET.split("\n")]
    position = min(secret_at, len(arrivals))
    output = _captured([*arrivals[:position], *echoed, *arrivals[position:]])

    masked = redacted_output(output, ((_SECRET, _MARK),))

    assert _SECRET not in masked.stdout
    for stream, text in (
        (ShellStream.STDOUT, masked.stdout),
        (ShellStream.STDERR, masked.stderr),
    ):
        counted = sum(run.lines for run in masked.order if run.stream is stream)
        assert counted == len(shell_output_lines(text))
        assert [
            line
            for line_stream, line, _at in ordered_lines(masked)
            if line_stream is stream
        ] == shell_output_lines(text)


def test_a_committed_order_reads_back_as_the_order_it_was() -> None:
    order = (
        ShellOutputRun(stream=ShellStream.STDOUT, lines=2, at=1.5),
        ShellOutputRun(stream=ShellStream.STDERR, lines=1, at=2.0),
    )

    assert recorded_order(committed_order(order)) == order
    assert recorded_order(None) is None
    assert recorded_order([]) == ()


def test_trailing_blank_lines_leave_the_order_with_the_lines() -> None:
    capture = ShellOutputCapture()
    capture.add(ShellStream.STDOUT, "out", 1.0)
    capture.add(ShellStream.STDERR, "err", 1.0)
    capture.add(ShellStream.STDOUT, "", 2.0)
    capture.add(ShellStream.STDERR, "", 3.0)
    capture.add(ShellStream.STDOUT, "", 3.0)

    capture.trim_trailing_blank_lines()

    assert capture.lines(ShellStream.STDOUT) == ["out"]
    assert capture.lines(ShellStream.STDERR) == ["err"]
    assert capture.order == (
        ShellOutputRun(stream=ShellStream.STDOUT, lines=1, at=1.0),
        ShellOutputRun(stream=ShellStream.STDERR, lines=1, at=1.0),
    )


@given(st.binary(max_size=200), st.integers(min_value=1, max_value=17))
def test_a_stream_cut_into_any_chunks_yields_the_same_lines(
    data: bytes,
    chunk_size: int,
) -> None:
    splitter = LineSplitter()
    lines: list[bytes] = []
    for offset in range(0, len(data), chunk_size):
        lines.extend(splitter.feed(data[offset : offset + chunk_size]))

    assert b"\n".join([*lines, splitter.open_line]) == data
