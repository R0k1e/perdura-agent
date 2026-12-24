"""Media presentation artifact renderers shared by the provider plugins.

The one PDF renderer: text extraction and page rasterization for the
presentations the planner derives or a provider declares
(`PDF_EXTRACTED_MARKDOWN`, `PDF_RENDERED_PAGES`). The Codex and litellm
services both realize their plans here; neither owns a copy.

This module imports `pypdfium2`, so only an implementation module -- a provider
service or input assembler -- may import it. A Plugin's registration path never
does.
"""

from __future__ import annotations

import base64
import hashlib
from collections import OrderedDict
from concurrent.futures import Future
from pathlib import Path
from threading import RLock

import pypdfium2 as pdfium
from perdura.abi.execution.workdir import runtime_media_presentations_root
from perdura.abi.plugin.media import (
    MediaBoundaryError,
    MediaPresentationKind,
    MediaProviderDiagnostic,
)
from perdura.abi.plugin.media_models import MediaInputRef, MediaPresentationPlan
from perdura.primitive.durable_io import make_directories
from pydantic import BaseModel, ConfigDict


class PreparedMediaBytes(BaseModel):
    """Immutable source bytes and their reusable wire encoding."""

    model_config = ConfigDict(frozen=True)

    raw: bytes
    sha256: str
    base64: str


_PREPARED_BYTES_LIMIT = 32 * 1024 * 1024
_prepared_bytes: OrderedDict[
    tuple[str, int, int, int, int, int], PreparedMediaBytes
] = OrderedDict()
_preparation_lock = RLock()
# PDFium forbids concurrent calls even when they address different documents.
_render_lock = RLock()
_render_cache_lock = RLock()
_rendering_plans: dict[str, Future[MediaRenderResult]] = {}
_preparing_bytes: dict[
    tuple[str, int, int, int, int, int], Future[PreparedMediaBytes]
] = {}
_rendered_plans: OrderedDict[
    str, tuple[MediaRenderResult, tuple[tuple[str, int, int, int, int, int], ...]]
] = OrderedDict()


def _file_identity(path: Path) -> tuple[str, int, int, int, int, int]:
    metadata = path.stat()
    return (
        str(path.resolve()),
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def prepare_media_bytes(path: str) -> PreparedMediaBytes:
    """Join preparation of an unchanged file; failures never enter the bounded cache."""
    source_path = Path(path)
    identity = _file_identity(source_path)
    with _preparation_lock:
        cached = _prepared_bytes.get(identity)
        if cached is not None:
            _prepared_bytes.move_to_end(identity)
            return cached
        existing = _preparing_bytes.get(identity)
        if existing is None:
            preparation: Future[PreparedMediaBytes] = Future()
            _preparing_bytes[identity] = preparation
        else:
            preparation = existing
    if existing is not None:
        return preparation.result()
    try:
        raw = source_path.read_bytes()
        prepared = PreparedMediaBytes(
            raw=raw,
            sha256=hashlib.sha256(raw).hexdigest(),
            base64=base64.b64encode(raw).decode("ascii"),
        )
        weight = len(prepared.raw) + len(prepared.base64)
        unchanged = _file_identity(source_path) == identity
        with _preparation_lock:
            if weight <= _PREPARED_BYTES_LIMIT and unchanged:
                _prepared_bytes[identity] = prepared
                while (
                    len(_prepared_bytes) > 128
                    or sum(
                        len(value.raw) + len(value.base64)
                        for value in _prepared_bytes.values()
                    )
                    > _PREPARED_BYTES_LIMIT
                ):
                    _prepared_bytes.popitem(last=False)
            preparation.set_result(prepared)
        return prepared
    except BaseException as exc:
        preparation.set_exception(exc)
        raise
    finally:
        with _preparation_lock:
            del _preparing_bytes[identity]


def media_input_ref(block: dict[str, object]) -> MediaInputRef:
    """Admit one ``media_ref`` block with its immutable-resource provenance."""

    def required(field: str) -> str:
        value = block.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"media_ref requires non-empty {field}")
        return value

    filename = block.get("filename")
    page = block.get("page")
    page_count = block.get("page_count")
    return MediaInputRef(
        path=required("path"),
        filename=filename if isinstance(filename, str) else "",
        media_type=required("media_type"),
        sha256=required("sha256"),
        source_path=required("source_path"),
        resource_id=required("resource_id"),
        page=page if isinstance(page, int) else None,
        page_count=page_count if isinstance(page_count, int) else None,
    )


def selects_the_whole_pdf(plan: MediaPresentationPlan) -> bool:
    """Whether the planned pages are every page, so the source goes as it is."""
    page_count = plan.source.page_count
    return page_count is not None and plan.pages == tuple(range(1, page_count + 1))


class MediaArtifactRef(BaseModel):
    """One materialized media presentation artifact."""

    model_config = ConfigDict(frozen=True)

    path: str
    media_type: str
    sha256: str
    source_sha256: str
    transform: tuple[tuple[str, str], ...]


class MediaRendererDiagnostic(BaseModel):
    """Structured renderer failure or unsupported diagnostic."""

    model_config = ConfigDict(frozen=True)

    location: str
    reason: str
    context: tuple[tuple[str, str], ...]


class MediaRenderResult(BaseModel):
    """Renderer output with artifacts and diagnostics."""

    model_config = ConfigDict(frozen=True)

    artifacts: tuple[MediaArtifactRef, ...] = ()
    diagnostics: tuple[MediaRendererDiagnostic, ...] = ()


class MediaRenderer:
    """Materialize planned media presentations under one artifact root."""

    def __init__(self, artifact_root: Path) -> None:
        self._artifact_root = artifact_root

    def render(self, plan: MediaPresentationPlan) -> MediaRenderResult:
        try:
            source_identity = _file_identity(Path(plan.source.path))
        except OSError:
            with _render_lock:
                return self._render_uncached(plan)
        cache_key = repr(
            (
                str(self._artifact_root.resolve()),
                source_identity,
                plan.model_dump_json(),
            )
        )
        with _render_cache_lock:
            cached = _rendered_plans.get(cache_key)
            if cached is not None:
                result, artifact_identities = cached
                try:
                    unchanged = (
                        tuple(
                            _file_identity(Path(artifact.path))
                            for artifact in result.artifacts
                        )
                        == artifact_identities
                    )
                except OSError:
                    unchanged = False
                if unchanged:
                    _rendered_plans.move_to_end(cache_key)
                    return result
            existing = _rendering_plans.get(cache_key)
            if existing is None:
                preparation: Future[MediaRenderResult] = Future()
                _rendering_plans[cache_key] = preparation
            else:
                preparation = existing
        if existing is not None:
            return preparation.result()
        try:
            with _render_lock:
                rendered = self._render_uncached(plan)
            with _render_cache_lock:
                if not rendered.diagnostics:
                    _rendered_plans[cache_key] = (
                        rendered,
                        tuple(
                            _file_identity(Path(artifact.path))
                            for artifact in rendered.artifacts
                        ),
                    )
                    while len(_rendered_plans) > 128:
                        _rendered_plans.popitem(last=False)
                preparation.set_result(rendered)
            return rendered
        except BaseException as exc:
            preparation.set_exception(exc)
            raise
        finally:
            with _render_cache_lock:
                del _rendering_plans[cache_key]

    def _render_uncached(self, plan: MediaPresentationPlan) -> MediaRenderResult:
        if plan.kind == MediaPresentationKind.PDF_EXTRACTED_MARKDOWN:
            return self._render_pdf_markdown(plan)
        if plan.kind == MediaPresentationKind.PDF_RENDERED_PAGES:
            return self._render_pdf_pages(plan)
        if plan.kind == MediaPresentationKind.DIRECT_DOCUMENT:
            return self._render_pdf_subset(plan)
        return _unsupported(
            plan,
            location="MediaRenderer.render",
            reason=f"presentation kind does not require renderer: {plan.kind.value}",
        )

    def _render_pdf_markdown(self, plan: MediaPresentationPlan) -> MediaRenderResult:
        source_path = Path(plan.source.path)
        diagnostic = _validate_source(
            plan, expected=MediaPresentationKind.PDF_EXTRACTED_MARKDOWN
        )
        if diagnostic is not None:
            return MediaRenderResult(diagnostics=(diagnostic,))

        document = pdfium.PdfDocument(source_path)
        try:
            page_count = len(document)
            page_numbers = plan.pages or tuple(range(1, page_count + 1))
            for page_number in page_numbers:
                _require_page_in_range(plan, page_number, page_count)
            page_texts = tuple(
                (page_number, _page_text(document, page_number - 1))
                for page_number in page_numbers
            )
        finally:
            document.close()

        markdown = _pdf_text_to_markdown(plan.source.filename, page_texts)
        artifact_path = self._artifact_path(
            plan,
            "pdf-markdown",
            _markdown_filename(plan.pages),
        )
        artifact_path.write_text(markdown, encoding="utf-8")
        artifact = _artifact_ref(
            path=artifact_path,
            media_type="text/markdown",
            source_sha256=plan.source.sha256,
            transform=(
                ("kind", MediaPresentationKind.PDF_EXTRACTED_MARKDOWN.value),
                ("page_count", str(len(page_texts))),
            ),
        )
        return MediaRenderResult(artifacts=(artifact,))

    def _render_pdf_subset(self, plan: MediaPresentationPlan) -> MediaRenderResult:
        """Extract the planned pages into one PDF holding only those pages."""
        diagnostic = _validate_source(
            plan, expected=MediaPresentationKind.DIRECT_DOCUMENT
        )
        if diagnostic is not None:
            return MediaRenderResult(diagnostics=(diagnostic,))
        if not plan.pages:
            return MediaRenderResult(
                diagnostics=(
                    _diagnostic(
                        plan,
                        location="MediaRenderer._render_pdf_subset",
                        reason="PDF document plan has no pages",
                    ),
                )
            )
        document = pdfium.PdfDocument(Path(plan.source.path))
        try:
            for page_number in plan.pages:
                _require_page_in_range(plan, page_number, len(document))
            subset = pdfium.PdfDocument.new()
            try:
                subset.import_pages(document, [page - 1 for page in plan.pages])
                artifact_path = self._artifact_path(
                    plan,
                    "pdf-document",
                    "pages-" + "-".join(str(page) for page in plan.pages) + ".pdf",
                )
                subset.save(artifact_path)
            finally:
                subset.close()
        finally:
            document.close()
        return MediaRenderResult(
            artifacts=(
                _artifact_ref(
                    path=artifact_path,
                    media_type="application/pdf",
                    source_sha256=plan.source.sha256,
                    transform=(
                        ("kind", MediaPresentationKind.DIRECT_DOCUMENT.value),
                        ("pages", ",".join(str(page) for page in plan.pages)),
                    ),
                ),
            )
        )

    def _render_pdf_pages(self, plan: MediaPresentationPlan) -> MediaRenderResult:
        diagnostic = _validate_source(
            plan, expected=MediaPresentationKind.PDF_RENDERED_PAGES
        )
        if diagnostic is not None:
            return MediaRenderResult(diagnostics=(diagnostic,))
        if not plan.pages:
            return MediaRenderResult(
                diagnostics=(
                    _diagnostic(
                        plan,
                        location="MediaRenderer._render_pdf_pages",
                        reason="PDF rendered-page plan has no pages",
                    ),
                )
            )

        source_path = Path(plan.source.path)
        document = pdfium.PdfDocument(source_path)
        try:
            artifacts = tuple(
                self._render_pdf_page(plan, document, page_number)
                for page_number in plan.pages
            )
        finally:
            document.close()
        return MediaRenderResult(artifacts=artifacts)

    def _render_pdf_page(
        self,
        plan: MediaPresentationPlan,
        document: pdfium.PdfDocument,
        page_number: int,
    ) -> MediaArtifactRef:
        _require_page_in_range(plan, page_number, len(document))
        artifact_path = self._artifact_path(
            plan,
            "pdf-pages",
            f"page-{page_number}.png",
        )
        page = document[page_number - 1]
        try:
            bitmap = page.render()
            try:
                bitmap.to_pil().save(artifact_path)
            finally:
                bitmap.close()
        finally:
            page.close()
        return _artifact_ref(
            path=artifact_path,
            media_type="image/png",
            source_sha256=plan.source.sha256,
            transform=(
                ("kind", MediaPresentationKind.PDF_RENDERED_PAGES.value),
                ("page", str(page_number)),
            ),
        )

    def _artifact_path(
        self, plan: MediaPresentationPlan, transform_dir: str, filename: str
    ) -> Path:
        digest_prefix = _validated_digest_prefix(plan.source.sha256)
        artifact_dir = self._artifact_root / digest_prefix / transform_dir
        _ensure_within_root(artifact_dir, self._artifact_root)
        make_directories(artifact_dir)
        artifact_path = artifact_dir / filename
        _ensure_within_root(artifact_path, self._artifact_root)
        return artifact_path


def _validate_source(
    plan: MediaPresentationPlan, *, expected: MediaPresentationKind
) -> MediaRendererDiagnostic | None:
    if plan.kind != expected:
        return _diagnostic(
            plan,
            location="MediaRenderer._validate_source",
            reason=f"unexpected presentation kind: expected={expected.value}",
        )
    if plan.source.media_type != "application/pdf":
        return _diagnostic(
            plan,
            location="MediaRenderer._validate_source",
            reason=f"expected application/pdf source, got {plan.source.media_type!r}",
        )
    source_path = Path(plan.source.path)
    if not source_path.is_file():
        return _diagnostic(
            plan,
            location="MediaRenderer._validate_source",
            reason=f"source path is not a file: {plan.source.path!r}",
        )
    digest_error = _digest_validation_error(plan.source.sha256)
    if digest_error:
        return _diagnostic(
            plan,
            location="MediaRenderer._validate_source",
            reason=digest_error,
        )
    return None


def _page_text(document: pdfium.PdfDocument, page_index: int) -> str:
    page = document[page_index]
    try:
        textpage = page.get_textpage()
        try:
            return textpage.get_text_range()
        finally:
            textpage.close()
    finally:
        page.close()


def _require_page_in_range(
    plan: MediaPresentationPlan, page_number: int, page_count: int
) -> None:
    if page_number < 1 or page_number > page_count:
        raise ValueError(
            "MediaRenderer: page out of range "
            f"page_number={page_number} page_count={page_count} "
            f"source_path={plan.source.path!r}"
        )


def _markdown_filename(pages: tuple[int, ...]) -> str:
    if not pages:
        return "document.md"
    return "pages-" + "-".join(str(page) for page in pages) + ".md"


def _pdf_text_to_markdown(
    filename: str, page_texts: tuple[tuple[int, str], ...]
) -> str:
    lines = [f"# {filename}", ""]
    for page_number, page_text in page_texts:
        lines.extend((f"## Page {page_number}", "", page_text.strip(), ""))
    return "\n".join(lines).rstrip() + "\n"


def _artifact_ref(
    *,
    path: Path,
    media_type: str,
    source_sha256: str,
    transform: tuple[tuple[str, str], ...],
) -> MediaArtifactRef:
    raw = path.read_bytes()
    return MediaArtifactRef(
        path=str(path),
        media_type=media_type,
        sha256=hashlib.sha256(raw).hexdigest(),
        source_sha256=source_sha256,
        transform=transform,
    )


def _unsupported(
    plan: MediaPresentationPlan, *, location: str, reason: str
) -> MediaRenderResult:
    return MediaRenderResult(
        diagnostics=(
            _diagnostic(
                plan,
                location=location,
                reason=reason,
            ),
        )
    )


def _diagnostic(
    plan: MediaPresentationPlan, *, location: str, reason: str
) -> MediaRendererDiagnostic:
    return MediaRendererDiagnostic(
        location=location,
        reason=reason,
        context=(
            ("kind", plan.kind.value),
            ("source_path", plan.source.path),
            ("source_media_type", plan.source.media_type),
            ("source_sha256", plan.source.sha256),
        ),
    )


def _validated_digest_prefix(digest: str) -> str:
    digest_error = _digest_validation_error(digest)
    if digest_error:
        raise ValueError(
            "MediaRenderer._validated_digest_prefix: invalid source digest "
            f"reason={digest_error!r} digest={digest!r}"
        )
    return digest[:16]


def _digest_validation_error(digest: str) -> str:
    if len(digest) != 64:
        return f"expected 64 hex characters, got length={len(digest)}"
    try:
        bytes.fromhex(digest)
    except ValueError:
        return "digest contains non-hex characters"
    return ""


def _ensure_within_root(path: Path, root: Path) -> None:
    resolved_path = path.resolve()
    resolved_root = root.resolve()
    if resolved_path == resolved_root:
        return
    if resolved_root in resolved_path.parents:
        return
    raise ValueError(
        "MediaRenderer._ensure_within_root: artifact path escapes root "
        f"path={str(resolved_path)!r} root={str(resolved_root)!r}"
    )


def render_presentation_artifacts(
    plan: MediaPresentationPlan,
) -> tuple[MediaArtifactRef, ...]:
    """Render one plan under its Task's runtime presentation root.

    The root is derived from the source's provenance path, which the Task
    workdir owns. A renderer diagnostic is raised as the media-boundary error
    every provider input assembler fails with.
    """

    provenance_path = plan.source.source_path
    if not Path(provenance_path).is_absolute():
        raise MediaBoundaryError(
            MediaProviderDiagnostic(
                location="render_presentation_artifacts",
                reason="media source provenance must be an absolute path",
                path=plan.source.path,
                expected_media_type=plan.source.media_type,
                actual_media_type=plan.source.media_type,
                plan_kind=plan.kind,
            )
        )
    artifact_root = runtime_media_presentations_root(
        _task_runtime_artifacts_root_for_media_path(provenance_path)
    )
    try:
        result = MediaRenderer(artifact_root).render(plan)
    except pdfium.PdfiumError as exc:
        raise MediaBoundaryError(
            MediaProviderDiagnostic(
                location="render_presentation_artifacts",
                reason=str(exc),
                path=plan.source.path,
                expected_media_type=plan.source.media_type,
                actual_media_type=plan.source.media_type,
                plan_kind=plan.kind,
            )
        ) from exc
    if result.diagnostics:
        diagnostic = result.diagnostics[0]
        raise MediaBoundaryError(
            MediaProviderDiagnostic(
                location=diagnostic.location,
                reason=diagnostic.reason,
                path=plan.source.path,
                expected_media_type=plan.output_media_type or plan.source.media_type,
                actual_media_type=plan.source.media_type,
                plan_kind=plan.kind,
            )
        )
    return result.artifacts


def _task_runtime_artifacts_root_for_media_path(path: str) -> Path:
    """Derive the Task runtime root from a resolved Agent workdir path.

    Provider media references carry the Agent-facing source path, not a host
    runtime path. The host can still locate the owning Task because the file
    path was resolved beneath its canonical ``workdir`` before this provider
    boundary is entered.
    """

    source_path = Path(path).resolve()
    for ancestor in (source_path.parent, *source_path.parents):
        if ancestor.name != "workdir":
            continue
        return ancestor.parent / "runtime"
    raise MediaBoundaryError(
        MediaProviderDiagnostic(
            path=path,
            expected_media_type="",
            actual_media_type="",
            plan_kind=MediaPresentationKind.UNSUPPORTED,
            reason=(
                "media source path is not beneath a Task workdir; provider "
                "cannot allocate a Task runtime presentation root"
            ),
            location="_task_runtime_artifacts_root_for_media_path",
        )
    )


__all__ = [
    "MediaArtifactRef",
    "MediaRenderResult",
    "MediaRenderer",
    "MediaRendererDiagnostic",
    "PreparedMediaBytes",
    "media_input_ref",
    "prepare_media_bytes",
    "render_presentation_artifacts",
    "selects_the_whole_pdf",
]
