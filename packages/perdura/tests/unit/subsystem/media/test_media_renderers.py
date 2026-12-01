"""Behavior tests for media presentation renderers."""

from __future__ import annotations

import hashlib
from pathlib import Path

import perdura.plugins.media_renderer as media_renderer
import pypdfium2 as pdfium
import pytest
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_models import (
    MediaInputRef,
    MediaPresentationPlan,
)
from perdura.plugins.media_renderer import MediaRenderer
from reportlab.pdfgen import canvas


def _write_pdf(path: Path, text: str) -> str:
    pdf_canvas = canvas.Canvas(str(path))
    pdf_canvas.drawString(72, 700, text)
    pdf_canvas.save()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pdf_source(path: Path, sha256: str) -> MediaInputRef:
    return MediaInputRef(
        path=str(path),
        filename=path.name,
        media_type="application/pdf",
        sha256=sha256,
        source_path=path.name,
        page_count=1,
    )


def test_pdf_markdown_renderer_writes_artifact_ref(tmp_path: Path) -> None:
    pdf_path = tmp_path / "report.pdf"
    source_sha = _write_pdf(pdf_path, "Alpha report")
    renderer = MediaRenderer(tmp_path / "artifacts")
    plan = MediaPresentationPlan(
        kind=MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        source=_pdf_source(pdf_path, source_sha),
        paths=(str(pdf_path),),
        output_media_type="text/markdown",
    )

    result = renderer.render(plan)

    assert result.diagnostics == ()
    assert len(result.artifacts) == 1
    artifact = result.artifacts[0]
    artifact_path = Path(artifact.path)
    assert artifact.media_type == "text/markdown"
    assert artifact.source_sha256 == source_sha
    assert artifact_path.is_file()
    assert artifact_path.is_relative_to(tmp_path / "artifacts")
    assert "Alpha report" in artifact_path.read_text(encoding="utf-8")
    assert (
        "kind",
        MediaPresentationKind.PDF_EXTRACTED_MARKDOWN.value,
    ) in artifact.transform


def test_pdf_page_renderer_writes_png_artifact_ref(tmp_path: Path) -> None:
    pdf_path = tmp_path / "visual.pdf"
    source_sha = _write_pdf(pdf_path, "Visual page")
    renderer = MediaRenderer(tmp_path / "artifacts")
    plan = MediaPresentationPlan(
        kind=MediaPresentationKind.PDF_RENDERED_PAGES,
        source=_pdf_source(pdf_path, source_sha),
        pages=(1,),
        output_media_type="image/png",
    )

    result = renderer.render(plan)

    assert result.diagnostics == ()
    assert len(result.artifacts) == 1
    artifact = result.artifacts[0]
    artifact_path = Path(artifact.path)
    assert artifact.media_type == "image/png"
    assert artifact.source_sha256 == source_sha
    assert artifact_path.is_file()
    assert artifact_path.is_relative_to(tmp_path / "artifacts")
    assert artifact_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert ("page", "1") in artifact.transform


def test_invalid_source_digest_returns_diagnostic_without_writing_artifact(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "report.pdf"
    _write_pdf(pdf_path, "Bad digest")
    artifact_root = tmp_path / "artifacts"
    plan = MediaPresentationPlan(
        kind=MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        source=_pdf_source(pdf_path, "not-a-sha"),
        paths=(str(pdf_path),),
        output_media_type="text/markdown",
    )

    result = MediaRenderer(artifact_root).render(plan)

    assert result.artifacts == ()
    assert len(result.diagnostics) == 1
    assert result.diagnostics[0].location == "MediaRenderer._validate_source"
    assert not artifact_root.exists()


def test_pdf_markdown_renderer_extracts_only_the_planned_pages(tmp_path: Path) -> None:
    pdf_path = tmp_path / "two-pages.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path))
    for text in ("Alpha page", "Beta page"):
        pdf_canvas.drawString(72, 700, text)
        pdf_canvas.showPage()
    pdf_canvas.save()
    source = _pdf_source(pdf_path, hashlib.sha256(pdf_path.read_bytes()).hexdigest())
    plan = MediaPresentationPlan(
        kind=MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        source=source,
        paths=(str(pdf_path),),
        pages=(2,),
        output_media_type="text/markdown",
    )

    result = MediaRenderer(tmp_path / "artifacts").render(plan)

    assert result.diagnostics == ()
    markdown = Path(result.artifacts[0].path).read_text(encoding="utf-8")
    assert "## Page 2" in markdown
    assert "Beta page" in markdown


@pytest.mark.parametrize(
    "kind",
    [
        MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        MediaPresentationKind.PDF_RENDERED_PAGES,
    ],
)
def test_pdf_renderer_reuses_complete_artifacts_and_rebuilds_removed_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: MediaPresentationKind,
) -> None:
    source_path = tmp_path / "retained.pdf"
    digest = _write_pdf(source_path, "Retained presentation")
    plan = MediaPresentationPlan(
        kind=kind, source=_pdf_source(source_path, digest), pages=(1,)
    )
    root = tmp_path / "presentations"
    pdf_document = media_renderer.pdfium.PdfDocument
    opens = 0

    def document(path: Path):
        nonlocal opens
        opens += 1
        return pdf_document(path)

    monkeypatch.setattr(media_renderer.pdfium, "PdfDocument", document)
    first = MediaRenderer(root).render(plan)
    retained = MediaRenderer(root).render(plan)
    assert retained == first
    assert opens == 1
    Path(first.artifacts[0].path).unlink()
    rebuilt = MediaRenderer(root).render(plan)
    assert rebuilt == first
    assert opens == 2


def test_pdf_document_renderer_extracts_only_the_planned_pages(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path))
    for number in range(1, 5):
        pdf_canvas.drawString(72, 700, f"unique-content-of-page-{number}")
        pdf_canvas.showPage()
    pdf_canvas.save()
    source = _pdf_source(pdf_path, hashlib.sha256(pdf_path.read_bytes()).hexdigest())
    plan = MediaPresentationPlan(
        kind=MediaPresentationKind.DIRECT_DOCUMENT,
        source=source,
        paths=(str(pdf_path),),
        pages=(3,),
        output_media_type="application/pdf",
    )

    result = MediaRenderer(tmp_path / "artifacts").render(plan)

    assert result.diagnostics == ()
    artifact = result.artifacts[0]
    assert artifact.media_type == "application/pdf"
    document = pdfium.PdfDocument(Path(artifact.path))
    try:
        assert len(document) == 1
        text = document[0].get_textpage().get_text_range()
    finally:
        document.close()
    assert "unique-content-of-page-3" in text
    assert Path(artifact.path).stat().st_size < pdf_path.stat().st_size
