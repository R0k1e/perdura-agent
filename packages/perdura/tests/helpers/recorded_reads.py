"""Compare what a Host and the CLI answer with a recorded answer.

A recording keeps every figure and every state of a response. Identities,
clocks, log positions and byte counts differ between runs, so each identity is
replaced by a name in order of first appearance and the others by a fixed one.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

RECORDINGS = Path(__file__).parents[1] / "fixtures" / "recorded_reads"
# Set to write the recording again instead of comparing with it.
RECORD_VARIABLE = "PERDURA_RECORD_READS"

_CLOCK = re.compile(
    r"(^|_)(at|ms|since|until|hour|seconds|after|before)$|^(bucket|hour)_start$"
    r"|^recorded_days$|^day_starts$|_per_hour$"
)
_POSITION = re.compile(r"(^|_)(seq|position|cursor|high_water|revision|version)$")
_SIZE = re.compile(r"(^|_)bytes$|^context_tokens$")
_IDENTITY = re.compile(r"(^|_)(id|ids|digest|refs?)$")


class _Names:
    """One name per identity, wherever it appears in the outputs."""

    def __init__(self) -> None:
        self._known: dict[str, str] = {}

    def learn(self, value: object, key: str = "") -> None:
        if isinstance(value, dict):
            for name, item in value.items():
                self.learn(item, name)
        elif isinstance(value, list):
            for item in value:
                self.learn(item, key)
        elif isinstance(value, str) and len(value) > 5 and _IDENTITY.search(key):
            kind = re.sub(r"_?ids?$", "", key) or "id"
            self._known.setdefault(value, f"<{kind} {len(self._known) + 1}>")

    def replaced(self, text: str) -> str:
        if text in self._known:
            return self._known[text]
        for value in sorted(self._known, key=len, reverse=True):
            text = text.replace(value, self._known[value])
        return text


def _comparable(value: object, names: _Names, key: str = "") -> object:
    if isinstance(value, dict):
        return {
            names.replaced(name): _comparable(item, names, name)
            for name, item in value.items()
        }
    if value is None or isinstance(value, bool):
        return value
    for pattern, name in ((_CLOCK, "time"), (_POSITION, "position"), (_SIZE, "size")):
        if pattern.search(key):
            return f"<{name}>"
    if isinstance(value, list):
        return [_comparable(item, names, key) for item in value]
    if isinstance(value, str):
        return names.replaced(value)
    # Sums of the same calls in another order may differ in the last bit.
    return round(value, 9) if isinstance(value, float) else value


def comparable_reads(reads: Mapping[str, object]) -> dict[str, object]:
    names = _Names()
    names.learn(dict(reads))
    return {name: _comparable(read, names, "") for name, read in reads.items()}


def _differences(expected: object, actual: object, path: str) -> Iterator[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in dict.fromkeys((*expected, *actual)):
            yield from _differences(
                expected.get(key, "<absent>"),
                actual.get(key, "<absent>"),
                f"{path}.{key}",
            )
    elif (
        isinstance(expected, list)
        and isinstance(actual, list)
        and len(expected) == len(actual)
    ):
        for index, (left, right) in enumerate(zip(expected, actual, strict=True)):
            yield from _differences(left, right, f"{path}[{index}]")
    elif expected != actual:
        yield f"{path}: recorded {expected!r}, answered {actual!r}"


def assert_recorded(name: str, reads: Mapping[str, object]) -> None:
    """Every read answers exactly what the recording of this name holds."""

    recording = RECORDINGS / f"{name}.json"
    actual = comparable_reads(reads)
    if os.environ.get(RECORD_VARIABLE):
        recording.parent.mkdir(exist_ok=True)
        recording.write_text(json.dumps(actual, indent=1) + "\n", encoding="utf-8")
        pytest.fail(f"Wrote {recording}; run again without {RECORD_VARIABLE}")
    expected = json.loads(recording.read_text(encoding="utf-8"))
    differences = [
        difference
        for read in dict.fromkeys((*expected, *actual))
        for difference in _differences(
            expected.get(read, "<absent>"), actual.get(read, "<absent>"), read
        )
    ]
    assert not differences, "\n".join(differences)


__all__ = ["assert_recorded", "comparable_reads"]
