"""Protocol writes and dependency diagnostics have distinct invocation scopes."""

from __future__ import annotations

import io
import sys

import pytest
from perdura.cli.protocol_stdout import protocol_stdout, reserve_protocol_stdout


def test_unreserved_output_uses_the_current_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    assert protocol_stdout() is stream


def test_nested_reservations_keep_protocol_output_and_restore_the_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = io.StringIO()
    diagnostics = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stderr", diagnostics)

    with reserve_protocol_stdout() as reserved:
        assert reserved is output
        print("dependency diagnostic")
        with reserve_protocol_stdout() as nested:
            assert nested is output
            print('{"ok": true}', file=protocol_stdout())
        print("another diagnostic")

    assert output.getvalue() == '{"ok": true}\n'
    assert diagnostics.getvalue() == "dependency diagnostic\nanother diagnostic\n"
    assert sys.stdout is output


def test_failed_invocation_does_not_poison_the_next_output_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = io.StringIO()
    second = io.StringIO()
    monkeypatch.setattr(sys, "stdout", first)
    with pytest.raises(ValueError, match="command refused"):
        with reserve_protocol_stdout():
            raise ValueError("command refused")
    assert sys.stdout is first

    monkeypatch.setattr(sys, "stdout", second)
    with reserve_protocol_stdout():
        print('{"second": true}', file=protocol_stdout())
    assert second.getvalue() == '{"second": true}\n'
    assert first.getvalue() == ""
    assert sys.stdout is second
