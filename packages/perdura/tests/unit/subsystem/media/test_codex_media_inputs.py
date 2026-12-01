"""Behavior tests for Codex media input materialization."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from perdura.abi.plugin.file_shown import FileShownFact, media_ref_for_file_shown
from perdura.abi.plugin.media import MediaBoundaryError
from perdura.plugins.builtin.openai_codex_provider.media_inputs import (
    codex_responses_parts_from_media_ref,
)
from perdura.primitive.identities import ResourceId
from reportlab.pdfgen import canvas


def _write_pdf(path: Path) -> str:
    pdf_canvas = canvas.Canvas(str(path))
    pdf_canvas.drawString(72, 700, "Runtime-owned presentation")
    pdf_canvas.save()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_codex_pdf_requires_absolute_recorded_source_provenance(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "tasks" / "task-1" / "workdir"
    workdir.mkdir(parents=True)
    pdf_path = workdir / "report.pdf"
    source_sha256 = _write_pdf(pdf_path)

    with pytest.raises(MediaBoundaryError):
        codex_responses_parts_from_media_ref(
            {
                "path": str(pdf_path),
                "filename": "report.pdf",
                "media_type": "application/pdf",
                "sha256": source_sha256,
                "source_path": "report.pdf",
                "resource_id": "resource:shown",
                "page_count": 1,
            },
            model="gpt-5",
        )


def test_codex_pdf_uses_source_provenance_for_runtime_presentation_root(
    tmp_path: Path,
) -> None:
    """A Resource-backed path remains readable after the source is removed."""

    workdir = tmp_path / "tasks" / "task-1" / "workdir"
    workdir.mkdir(parents=True)
    source_path = workdir / "report.pdf"
    source_sha256 = _write_pdf(source_path)
    resource_path = (
        tmp_path / "resources" / "sha256" / source_sha256[:2] / source_sha256[2:]
    )
    resource_path.parent.mkdir(parents=True)
    resource_path.write_bytes(source_path.read_bytes())
    source_path.unlink()

    parts = codex_responses_parts_from_media_ref(
        {
            "path": str(resource_path),
            "filename": "report.pdf",
            "media_type": "application/pdf",
            "sha256": source_sha256,
            "source_path": str(source_path),
            "resource_id": "resource:shown",
            "page_count": 1,
        },
        model="gpt-5",
    )

    assert parts[0]["type"] == "input_text"
    presentation_text = parts[0].get("text")
    assert isinstance(presentation_text, str)
    assert "Runtime-owned presentation" in presentation_text
    presentation_root = (
        tmp_path / "tasks" / "task-1" / "runtime" / "media-presentations"
    )
    assert tuple(presentation_root.iterdir())


def test_a_shown_pdf_page_reaches_codex_input_alone(tmp_path: Path) -> None:
    workdir = tmp_path / "tasks" / "task-1" / "workdir"
    workdir.mkdir(parents=True)
    pdf_path = workdir / "report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path))
    for text in ("alpha page text", "bravo page text", "charlie page text"):
        pdf_canvas.drawString(72, 700, text)
        pdf_canvas.showPage()
    pdf_canvas.save()
    fact = FileShownFact(
        path=str(pdf_path),
        filename="report.pdf",
        media_type="application/pdf",
        sha256=hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
        page=2,
        page_count=3,
        source_path=str(pdf_path),
        resource_id=ResourceId("resource:shown"),
        resource_path=str(pdf_path),
    )
    block = media_ref_for_file_shown(fact)
    assert block is not None

    parts = codex_responses_parts_from_media_ref(block.model_dump(), model="gpt-5")

    sent = "\n".join(str(part.get("text")) for part in parts)
    assert "bravo page text" in sent
    assert "alpha page text" not in sent
    assert "charlie page text" not in sent
