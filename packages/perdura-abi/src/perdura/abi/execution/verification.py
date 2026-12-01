"""The comparison authority behind the root ``verify`` primitive.

One call compares one case: it runs the function it was given and compares
the result with the expected value. A mismatch raises :class:`CheckFailed`.
The difference stays on the report. The Agent sentence does not carry the
expected or actual values, because ``step.report`` ``error_sentence`` reads
that sentence and another branch owns its wording.

World calls stay outside ``fn``. This module only runs the function it was
given; it does not await it.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from perdura.primitive.json import is_string_object_mapping
from perdura.primitive.text import CELL_MARK, clip_cell
from pydantic import BaseModel, ConfigDict, field_validator

ITEM_EXCERPT_CHARACTERS = 160

# What a passing check may cost the Step audit and, through it, the next
# Step's mailbox line. Declared here, beside the receipt it bounds, because
# the sandbox applies it when it builds the receipt and the Host reads the
# already-bounded value back.
CHECK_LABEL_CHARACTERS = 48

# The audit row a passing call leaves. The registered root tool composes this
# name from ``module=""`` and ``name="verify"``.
VERIFY_TOOL_NAME = "verify"
RERUN_REMEDY = (
    "Change the procedure or the expectation that produced this, then rerun it "
    "on the same items."
)
_WORLD_CALL = (
    "verify: world calls stay outside fn; verify only runs the function it was given"
)

# The sentence of the contract below that names a WorkItem; a run that
# withdraws work drops it.
VERIFY_WORK_ITEM_SENTENCE = " Do not verify a WorkItem."

# The Agent-visible contract, stated once. The first paragraph is what the
# static catalog shows; the rest is man()-only.
VERIFY_SIGNATURE = (
    'await verify(label: str, fn: Callable, case: {"args": list[object], '
    '"expected": object}) -> report'
)
VERIFY_DOC = (
    "Call fn(*case['args']) and compare the result with case['expected'], "
    "one case per call. A mismatch raises verify.CheckFailed; "
    "the difference stays on the report. "
    "If you will run the check again, define fn as a top-level function and pass its name, not a lambda."
    f"{VERIFY_WORK_ITEM_SENTENCE}\n"
    "\n"
    "Keep world calls outside fn: verify only runs the function it was given. "
    "A passing call prints nothing. A passing check is a receipt, not a new "
    "instruction. The report has .passed, .difference, "
    ".expected, .actual, and .render()."
)


@dataclass(frozen=True, slots=True)
class VerifyCaseReport:
    """What one ``verify`` call compared and the first difference it found."""

    label: str
    expected: str
    actual: str
    difference: str

    @property
    def passed(self) -> bool:
        return not self.difference

    def render(self) -> str:
        lines = [f"verify {self.label!r}: {'matched' if self.passed else 'mismatch'}"]
        if not self.passed:
            lines.append(f"  difference: {self.difference}")
        return "\n".join(lines)

    def __repr__(self) -> str:
        return f"<VerifyCaseReport {self.render()}>"


class CheckFailed(Exception):
    """A ``verify`` call found a result it did not accept."""

    def __init__(self, report: VerifyCaseReport) -> None:
        self.report = report
        # The difference stays on ``report``. This sentence is what
        # ``step.report`` ``error_sentence`` reads, and another branch owns
        # that sentence, so the expected and actual values are not copied here.
        super().__init__(f"verify {report.label!r} did not match.\n{RERUN_REMEDY}")

    @property
    def agent_sentence(self) -> str:
        """The failure sentence, without the expected or actual values."""

        return str(self)


class VerifyPassReceipt(BaseModel):
    """What one passing ``verify`` call states, bounded where it is built.

    The audit row's ``result`` for a passing call, and the only input the
    Host's ``step.check_receipt`` reads. It carries the label, not the
    expected or actual value: a receipt states that a check passed, while
    the report the Agent's own Python receives keeps the difference.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str

    @field_validator("label")
    @classmethod
    def _bound_label(cls, value: str) -> str:
        return clip_cell(value, CHECK_LABEL_CHARACTERS)


def verify_pass_receipt(report: VerifyCaseReport) -> VerifyPassReceipt:
    """The receipt one passing :func:`run_verify` hands the Step audit."""

    return VerifyPassReceipt(label=report.label)


def run_verify(
    label: str,
    fn: Callable[..., object],
    case: Mapping[str, object],
) -> VerifyCaseReport:
    """Compare one case: the single comparison authority."""

    checked_label = _required_label(label)
    _require_local_function(fn)
    args, expected = _case(case)
    actual = _call(fn, args)
    try:
        matched = actual == expected
    except TypeError:
        matched = False
    report = VerifyCaseReport(
        label=checked_label,
        expected=_excerpt(expected),
        actual=_excerpt(actual),
        difference="" if matched else _equal_difference(expected, actual),
    )
    return _finish(report)


def _finish(report: VerifyCaseReport) -> VerifyCaseReport:
    if not report.passed:
        raise CheckFailed(report)
    return report


def _required_label(label: object) -> str:
    if not isinstance(label, str) or not label.strip():
        raise ValueError("verify: label must be non-empty text")
    return label.strip()


def _require_local_function(fn: object) -> None:
    if not callable(fn) or isinstance(fn, type):
        raise ValueError("verify: fn must be a callable")
    if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
        raise ValueError(_WORLD_CALL)


def _case(case: object) -> tuple[list[object], object]:
    if not isinstance(case, Mapping):
        raise ValueError(
            "verify: case must be a mapping with exactly args and expected"
        )
    try:
        keys = set(case)
    except TypeError as error:
        raise ValueError(
            "verify: case must be a mapping with exactly args and expected"
        ) from error
    if keys != {"args", "expected"} or not is_string_object_mapping(case):
        raise ValueError(
            "verify: case must be a mapping with exactly args and expected"
        )
    recorded: Mapping[str, object] = case
    raw_args = recorded["args"]
    if not isinstance(raw_args, list):
        raise ValueError("verify: case args must be a list")
    args: list[object] = []
    for item in raw_args:
        args.append(item)
    expected: object = recorded["expected"]
    return args, expected


def _call(fn: Callable[..., object], args: list[object]) -> object:
    try:
        actual = fn(*args)
    except TypeError as error:
        raise ValueError(
            f"verify: fn raised {type(error).__name__}: {error}"
        ) from error
    if inspect.isawaitable(actual):
        closer = getattr(type(actual), "close", None)
        if callable(closer):
            closer(actual)
        raise ValueError(_WORLD_CALL)
    return actual


def _equal_difference(expected: object, actual: object) -> str:
    if type(expected) is not type(actual):
        return f"expected a {type(expected).__name__}, got a {type(actual).__name__}"
    if isinstance(expected, str) and isinstance(actual, str):
        return _text_difference(expected, actual)
    expected_pairs, actual_pairs = _pairs(expected), _pairs(actual)
    if expected_pairs is not None and actual_pairs is not None:
        return _mapping_difference(expected_pairs, actual_pairs)
    expected_items, actual_items = _sequence(expected), _sequence(actual)
    if expected_items is not None and actual_items is not None:
        return _sequence_difference(expected_items, actual_items)
    return "values differ"


def _pairs(value: object) -> dict[object, object] | None:
    if not isinstance(value, Mapping):
        return None
    return dict(value.items())


def _sequence(value: object) -> tuple[object, ...] | None:
    if not isinstance(value, list | tuple):
        return None
    return tuple(value)


def _text_difference(expected: str, actual: str) -> str:
    for position, (want, got) in enumerate(zip(expected, actual, strict=False)):
        if want != got:
            return f"position {position}: expected {want!r}, actual {got!r}"
    shorter = min(len(expected), len(actual))
    return (
        f"position {shorter}: expected length {len(expected)}, "
        f"actual length {len(actual)}"
    )


def _sequence_difference(
    expected: tuple[object, ...],
    actual: tuple[object, ...],
) -> str:
    for position, (want, got) in enumerate(zip(expected, actual, strict=False)):
        if want != got:
            return (
                f"index {position}: expected {_excerpt(want)}, actual {_excerpt(got)}"
            )
    return f"expected {len(expected)} items, actual {len(actual)} items"


def _mapping_difference(
    expected: dict[object, object], actual: dict[object, object]
) -> str:
    missing = [key for key in expected if key not in actual]
    unexpected = [key for key in actual if key not in expected]
    changed = [
        key for key in expected if key in actual and expected[key] != actual[key]
    ]
    parts: list[str] = []
    if missing:
        parts.append(f"missing keys {_excerpt(missing)}")
    if unexpected:
        parts.append(f"unexpected keys {_excerpt(unexpected)}")
    if changed:
        first = changed[0]
        parts.append(
            f"key {first!r}: expected {_excerpt(expected[first])}, "
            f"actual {_excerpt(actual[first])}"
            + (f", {CELL_MARK} ({len(changed) - 1} more)" if len(changed) > 1 else "")
        )
    return "; ".join(parts) or "values differ"


def _excerpt(value: object) -> str:
    try:
        text = repr(value)
    except Exception as error:
        text = f"<{type(value).__name__}: repr raised {type(error).__name__}>"
    return clip_cell(text, ITEM_EXCERPT_CHARACTERS)


__all__ = [
    "CHECK_LABEL_CHARACTERS",
    "ITEM_EXCERPT_CHARACTERS",
    "RERUN_REMEDY",
    "VERIFY_DOC",
    "VERIFY_SIGNATURE",
    "VERIFY_TOOL_NAME",
    "VERIFY_WORK_ITEM_SENTENCE",
    "CheckFailed",
    "VerifyCaseReport",
    "VerifyPassReceipt",
    "run_verify",
    "verify_pass_receipt",
]
