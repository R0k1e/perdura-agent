"""``done_when`` claim-list declaration validation.

A claim is judged, not executed: ``done_when`` is one natural-language sentence, never
Python source and never executed. Live declaration (``work.create`` / ``revise``)
requires a non-empty sentence, or a one-element list of that sentence. Decode of
historical facts stays lenient: a stored string becomes a one-element tuple; empty,
missing, and retired mappings become absent. Behavior through the real
``work.create``/``.complete()`` boundary is covered by
``packages/perdura/tests/integration/runtime/test_a_completion_is_not_judged.py``
and ``test_work_item_done_when_is_a_list.py``; this file covers only the
pure declaration contract.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.done_when import DoneWhenDeclaration
from perdura.abi.execution.work_claim import (
    MAX_CLAIM_CLAUSES,
    MAX_CLAIM_UTF8_BYTES,
    ClaimValidationError,
    validate_claim,
)


def test_blank_or_absent_decode_validates_to_none() -> None:
    assert validate_claim(None) is None
    assert validate_claim("") is None
    assert validate_claim("   ") is None
    assert validate_claim([]) is None


def test_historical_string_decodes_to_a_one_element_tuple() -> None:
    claim = validate_claim("  the report is accurate and complete  ")

    assert claim == ("the report is accurate and complete",)


@pytest.mark.parametrize(
    "source",
    (
        # Python-looking syntax inside prose: accepted as prose, never parsed.
        "the script should end with 'return True' when the deliverable is done",
        "import os; os.system('rm -rf /') -- this text alone proves nothing runs",
        "def ready():\n    return True\nready()",
        "a lambda: True is not a valid predicate here, only English is read",
        "the four images each show the model wearing every garment from its own look",
    ),
)
def test_declaration_accepts_python_looking_prose_unparsed(source: str) -> None:
    claim = validate_claim(source)

    assert claim == (source.strip(),)


def test_declared_list_is_trimmed_and_persisted_as_a_tuple() -> None:
    claim = validate_claim(
        ["  a file at results.md contains the weekly schedule  "],
        declared_by=DoneWhenDeclaration.WORK_CREATE,
    )

    assert claim == ("a file at results.md contains the weekly schedule",)


def test_create_accepts_a_bare_sentence() -> None:
    claim = validate_claim(
        "the report is accurate and complete",
        declared_by=DoneWhenDeclaration.WORK_CREATE,
    )

    assert claim == ("the report is accurate and complete",)


def test_create_refuses_omitted_empty_and_mapping() -> None:
    for value in (None, "", "   ", [], {}, {"source": "return True"}):
        with pytest.raises(ClaimValidationError):
            validate_claim(value, declared_by=DoneWhenDeclaration.WORK_CREATE)


def test_oversized_declaration_is_rejected() -> None:
    oversized = "the deliverable is correct " + ("x" * MAX_CLAIM_UTF8_BYTES)

    with pytest.raises(ClaimValidationError, match="exceeds the maximum size"):
        validate_claim(oversized)
    with pytest.raises(ClaimValidationError, match="exceeds the maximum size"):
        validate_claim([oversized], declared_by=DoneWhenDeclaration.WORK_CREATE)


def test_too_many_clauses_are_rejected() -> None:
    too_many = [f"clause {index}" for index in range(MAX_CLAIM_CLAUSES + 1)]

    with pytest.raises(ClaimValidationError, match="maximum number of clauses"):
        validate_claim(too_many, declared_by=DoneWhenDeclaration.WORK_CREATE)


def test_an_unrecognized_mapping_shape_is_rejected() -> None:
    with pytest.raises(ClaimValidationError):
        validate_claim({"unexpected": "shape"})


def test_a_non_string_non_sequence_declaration_is_rejected() -> None:
    with pytest.raises(ClaimValidationError, match="list of natural-language strings"):
        validate_claim(123)
