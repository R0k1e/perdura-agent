from __future__ import annotations

from datetime import date
from pathlib import Path
from uuid import UUID

from perdura.kernel.execution.public_value_projection import (
    PythonValueProjectionMode,
    project_python_value,
)
from pydantic import BaseModel


class _Record(BaseModel):
    path: Path
    day: date


class _TextOnly:
    def __str__(self) -> str:
        return "text-only"


class _BrokenText:
    def __str__(self) -> str:
        raise RuntimeError("broken text")


def test_project_python_value_preserves_json_and_standard_encodings() -> None:
    projection = project_python_value(
        {
            "path": Path("/tmp/result.md"),
            "record": _Record(path=Path("/tmp/nested.md"), day=date(2026, 9, 8)),
            "uuid": UUID("00000000-0000-0000-0000-000000000001"),
        },
        fallback_excerpt="<excerpt>",
    )

    assert projection.mode is PythonValueProjectionMode.JSON
    assert projection.value == {
        "path": "/tmp/result.md",
        "record": {"path": "/tmp/nested.md", "day": "2026-09-08"},
        "uuid": "00000000-0000-0000-0000-000000000001",
    }


def test_project_python_value_uses_text_for_unknown_leaves() -> None:
    projection = project_python_value(
        {"answer": _TextOnly()},
        fallback_excerpt="<excerpt>",
    )

    assert projection.mode is PythonValueProjectionMode.TEXT
    assert projection.value == {"answer": "text-only"}


def test_project_python_value_uses_bounded_excerpt_when_text_fails() -> None:
    projection = project_python_value(
        {"answer": _BrokenText()},
        fallback_excerpt="<bounded excerpt>",
    )

    assert projection.mode is PythonValueProjectionMode.EXCERPT
    assert projection.value == "<bounded excerpt>"
