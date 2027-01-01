"""Behavior tests for media presentation renderers."""

from __future__ import annotations

import hashlib
from pathlib import Path

import perdura.plugins.media_renderer as media_renderer
import pypdfium2 as pdfium
import pytest
from perdura.abi.plugin.media import MediaBoundaryError, MediaPresentationKind
from perdura.abi.plugin.media_models import (
    MediaInputRef,
    MediaPresentationPlan,
)
from perdura.plugins.media_renderer import render_presentation_artifacts
from reportlab.pdfgen import canvas


def _plan(
    tmp_path: Path,
    kind: MediaPresentationKind,
    *texts: str,
    pages: tuple[int, ...] = (),
    sha256: str | None = None,
) -> MediaPresentationPlan:
    """A plan for a PDF in a Task workdir that holds one page for each text."""
    path = tmp_path / "workdir" / "report.pdf"
    path.parent.mkdir()
    pdf_canvas = canvas.Canvas(str(path))
    for text in texts:
        pdf_canvas.drawString(72, 700, text)
        pdf_canvas.showPage()
    pdf_canvas.save()
    return MediaPresentationPlan(
        kind=kind,
        source=MediaInputRef(
            path=str(path),
            filename=path.name,
            media_type="application/pdf",
            sha256=sha256 or hashlib.sha256(path.read_bytes()).hexdigest(),
            source_path=str(path),
            page_count=len(texts),
        ),
        pages=pages,
    )


def test_markdown_holds_the_text_of_every_page(tmp_path: Path) -> None:
    plan = _plan(
        tmp_path, MediaPresentationKind.PDF_EXTRACTED_MARKDOWN, "Alpha", "Beta"
    )

    (artifact,) = render_presentation_artifacts(plan)

    assert artifact.media_type == "text/markdown"
    assert Path(artifact.path).is_relative_to(tmp_path / "runtime")
    markdown = Path(artifact.path).read_text(encoding="utf-8")
    assert "Alpha" in markdown
    assert "Beta" in markdown


def test_markdown_holds_only_the_planned_pages(tmp_path: Path) -> None:
    plan = _plan(
        tmp_path,
        MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        "Alpha",
        "Beta",
        pages=(2,),
    )

    (artifact,) = render_presentation_artifacts(plan)

    markdown = Path(artifact.path).read_text(encoding="utf-8")
    assert "## Page 2" in markdown
    assert "Beta" in markdown
    assert "Alpha" not in markdown


def test_each_planned_page_becomes_one_png(tmp_path: Path) -> None:
    plan = _plan(
        tmp_path,
        MediaPresentationKind.PDF_RENDERED_PAGES,
        "One",
        "Two",
        "Three",
        pages=(1, 3),
    )

    artifacts = render_presentation_artifacts(plan)

    contents = [Path(artifact.path).read_bytes() for artifact in artifacts]
    assert [artifact.media_type for artifact in artifacts] == ["image/png"] * 2
    assert all(content.startswith(b"\x89PNG\r\n\x1a\n") for content in contents)
    assert contents[0] != contents[1]


def test_a_page_extract_holds_only_the_planned_pages(tmp_path: Path) -> None:
    texts = tuple(f"unique-content-of-page-{number}" for number in range(1, 5))
    plan = _plan(tmp_path, MediaPresentationKind.DIRECT_DOCUMENT, *texts, pages=(3,))

    (artifact,) = render_presentation_artifacts(plan)

    assert artifact.media_type == "application/pdf"
    document = pdfium.PdfDocument(Path(artifact.path))
    try:
        assert len(document) == 1
        text = document[0].get_textpage().get_text_range()
    finally:
        document.close()
    assert texts[2] in text
    assert Path(artifact.path).stat().st_size < Path(plan.source.path).stat().st_size


@pytest.mark.parametrize(
    ("pages", "sha256", "reason"),
    [((), "not-a-sha", "digest"), ((2,), None, "page 2"), ((0,), None, "page 0")],
)
def test_a_plan_that_cannot_be_rendered_is_refused_and_writes_nothing(
    tmp_path: Path, pages: tuple[int, ...], sha256: str | None, reason: str
) -> None:
    plan = _plan(
        tmp_path,
        MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        "Only page",
        pages=pages,
        sha256=sha256,
    )

    with pytest.raises(MediaBoundaryError, match=reason):
        render_presentation_artifacts(plan)

    assert not (tmp_path / "runtime").exists()


def test_a_file_that_is_not_a_pdf_or_is_gone_is_refused(tmp_path: Path) -> None:
    plan = _plan(tmp_path, MediaPresentationKind.PDF_EXTRACTED_MARKDOWN, "Alpha")

    Path(plan.source.path).write_bytes(b"not a PDF")
    with pytest.raises(MediaBoundaryError):
        render_presentation_artifacts(plan)
    Path(plan.source.path).unlink()
    with pytest.raises(MediaBoundaryError):
        render_presentation_artifacts(plan)


@pytest.mark.parametrize(
    "kind",
    [
        MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        MediaPresentationKind.PDF_RENDERED_PAGES,
    ],
)
def test_artifacts_are_reused_until_one_is_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: MediaPresentationKind,
) -> None:
    plan = _plan(tmp_path, kind, "Retained presentation", pages=(1,))
    pdf_document = media_renderer.pdfium.PdfDocument
    opens = 0

    def document(path: Path):
        nonlocal opens
        opens += 1
        return pdf_document(path)

    monkeypatch.setattr(media_renderer.pdfium, "PdfDocument", document)
    first = render_presentation_artifacts(plan)
    assert render_presentation_artifacts(plan) == first
    assert opens == 1
    Path(first[0].path).unlink()
    assert render_presentation_artifacts(plan) == first
    assert opens == 2
