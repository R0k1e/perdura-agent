"""Behavior tests for `capture_file_content` (whole-file write capture).

Pure and platform-independent: exercises the real filesystem through `tmp_path`
so a threshold/encoding refusal is proven against a real stat and a real read,
not a mock. `real_open`/`real_stat` are passed explicitly (`builtins.open`/
`os.stat`), mirroring exactly how `patches.py` supplies them from its own
pre-patch closures.
"""

from __future__ import annotations

import builtins
import os
from pathlib import Path

from perdura.abi.execution.file_content_capture import capture_file_content
from perdura.abi.execution.file_write_capture import WriteContentCaptureStatus
from perdura.primitive.hash import sha256_hex_bytes


def test_captures_utf8_text_within_threshold(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    path.write_text("hello, world", encoding="utf-8")

    captured = capture_file_content(
        str(path),
        threshold_bytes=1024,
        real_open=builtins.open,
        real_stat=os.stat,
    )

    assert captured.status is WriteContentCaptureStatus.CAPTURED
    assert captured.text == "hello, world"
    assert captured.sha256 == sha256_hex_bytes(path.read_bytes())


def test_missing_path_is_absent_not_a_refusal(tmp_path: Path) -> None:
    path = tmp_path / "never-existed.txt"

    captured = capture_file_content(
        str(path),
        threshold_bytes=1024,
        real_open=builtins.open,
        real_stat=os.stat,
    )

    assert captured.status is WriteContentCaptureStatus.ABSENT
    assert captured.text is None


def test_over_threshold_carries_no_fabricated_text(tmp_path: Path) -> None:
    path = tmp_path / "big.bin"
    path.write_bytes(b"x" * 2048)

    captured = capture_file_content(
        str(path),
        threshold_bytes=1024,
        real_open=builtins.open,
        real_stat=os.stat,
    )

    assert captured.status is WriteContentCaptureStatus.OVER_THRESHOLD
    assert captured.text is None
    assert captured.sha256 is None


def test_non_utf8_bytes_carry_no_fabricated_text(tmp_path: Path) -> None:
    path = tmp_path / "binary.dat"
    path.write_bytes(b"\xff\xfe\x00\x01")

    captured = capture_file_content(
        str(path),
        threshold_bytes=1024,
        real_open=builtins.open,
        real_stat=os.stat,
    )

    assert captured.status is WriteContentCaptureStatus.NOT_UTF8
    assert captured.text is None
    assert captured.sha256 == sha256_hex_bytes(path.read_bytes())


def test_directory_is_not_a_regular_file(tmp_path: Path) -> None:
    directory = tmp_path / "a_directory"
    directory.mkdir()

    captured = capture_file_content(
        str(directory),
        threshold_bytes=1024,
        real_open=builtins.open,
        real_stat=os.stat,
    )

    assert captured.status is WriteContentCaptureStatus.NOT_A_REGULAR_FILE
    assert captured.text is None


def test_absent_and_over_threshold_are_distinct_statuses(tmp_path: Path) -> None:
    """Item 8's distinction, proven at the capture primitive itself."""
    missing = tmp_path / "missing.txt"
    oversized = tmp_path / "oversized.txt"
    oversized.write_bytes(b"y" * 2048)

    missing = capture_file_content(
        str(missing), threshold_bytes=1024, real_open=builtins.open, real_stat=os.stat
    )
    oversized = capture_file_content(
        str(oversized),
        threshold_bytes=1024,
        real_open=builtins.open,
        real_stat=os.stat,
    )

    assert missing.status is WriteContentCaptureStatus.ABSENT
    assert oversized.status is WriteContentCaptureStatus.OVER_THRESHOLD
    assert missing.status != oversized.status
