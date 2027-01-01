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
import re
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from threading import Lock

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


class MediaArtifactRef(BaseModel):
    """One materialized media presentation artifact."""

    model_config = ConfigDict(frozen=True)

    path: str
    media_type: str


_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_PREPARED_BYTES_LIMIT = 32 * 1024 * 1024

type _FileIdentity = tuple[str, int, int, int, int, int]


class _JoinedAttempts[Result]:
    """Concurrent callers of one key join one attempt and see how it ended."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._running: dict[object, Future[Result]] = {}

    def join(self, key: object, attempt: Callable[[], Result]) -> Result:
        with self._lock:
            running = self._running.get(key)
            if running is None:
                own: Future[Result] = Future()
                self._running[key] = own
        if running is not None:
            return running.result()
        try:
            result = attempt()
            own.set_result(result)
            return result
        except BaseException as exc:
            own.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._running[key]


_preparations = _JoinedAttempts[PreparedMediaBytes]()
_prepared_bytes: OrderedDict[_FileIdentity, PreparedMediaBytes] = OrderedDict()
_prepared_bytes_lock = Lock()
_renderings = _JoinedAttempts[tuple[MediaArtifactRef, ...]]()
# PDFium forbids concurrent calls even when they address different documents. The
# lock also guards the retained presentations.
_render_lock = Lock()
_rendered_plans: OrderedDict[
    str, tuple[tuple[MediaArtifactRef, ...], tuple[_FileIdentity, ...]]
] = OrderedDict()


def _file_identity(path: Path) -> _FileIdentity:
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
    return _preparations.join(identity, lambda: _prepared(source_path, identity))


def _prepared(source_path: Path, identity: _FileIdentity) -> PreparedMediaBytes:
    with _prepared_bytes_lock:
        cached = _prepared_bytes.get(identity)
        if cached is not None:
            _prepared_bytes.move_to_end(identity)
            return cached
    raw = source_path.read_bytes()
    prepared = PreparedMediaBytes(
        raw=raw,
        sha256=hashlib.sha256(raw).hexdigest(),
        base64=base64.b64encode(raw).decode("ascii"),
    )
    if (
        _weight(prepared) <= _PREPARED_BYTES_LIMIT
        and _file_identity(source_path) == identity
    ):
        with _prepared_bytes_lock:
            _prepared_bytes[identity] = prepared
            while (
                len(_prepared_bytes) > 128
                or sum(map(_weight, _prepared_bytes.values())) > _PREPARED_BYTES_LIMIT
            ):
                _prepared_bytes.popitem(last=False)
    return prepared


def _weight(prepared: PreparedMediaBytes) -> int:
    return len(prepared.raw) + len(prepared.base64)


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


def _retained_artifacts(cache_key: str) -> tuple[MediaArtifactRef, ...] | None:
    """The artifacts of an earlier rendering, while every file is still that one."""
    cached = _rendered_plans.get(cache_key)
    if cached is None:
        return None
    artifacts, identities = cached
    try:
        unchanged = _artifact_identities(artifacts) == identities
    except OSError:
        unchanged = False
    if not unchanged:
        return None
    _rendered_plans.move_to_end(cache_key)
    return artifacts


def _artifact_identities(
    artifacts: tuple[MediaArtifactRef, ...],
) -> tuple[_FileIdentity, ...]:
    return tuple(_file_identity(Path(artifact.path)) for artifact in artifacts)


def _render(
    plan: MediaPresentationPlan, artifact_root: Path
) -> tuple[MediaArtifactRef, ...]:
    source = plan.source
    if source.media_type != "application/pdf":
        raise _refusal(plan, "the source is not a PDF")
    if not Path(source.path).is_file():
        raise _refusal(plan, "the source path is not a file")
    if _SHA256.fullmatch(source.sha256) is None:
        raise _refusal(plan, "the source digest is not 64 hex characters")
    directory = artifact_root / source.sha256[:16] / plan.kind.value
    document = pdfium.PdfDocument(Path(source.path))
    try:
        page_count = len(document)
        pages = plan.pages or tuple(range(1, page_count + 1))
        for page in pages:
            if not 1 <= page <= page_count:
                raise _refusal(plan, f"page {page} is not one of {page_count}")
        make_directories(directory)
        if plan.kind == MediaPresentationKind.PDF_RENDERED_PAGES:
            return tuple(_page_image(document, page, directory) for page in pages)
        name = "pages-" + "-".join(map(str, plan.pages)) if plan.pages else "document"
        if plan.kind == MediaPresentationKind.PDF_EXTRACTED_MARKDOWN:
            path = directory / f"{name}.md"
            path.write_text(
                _pdf_text_to_markdown(
                    source.filename,
                    tuple((page, _page_text(document, page - 1)) for page in pages),
                ),
                encoding="utf-8",
            )
            return (MediaArtifactRef(path=str(path), media_type="text/markdown"),)
        if plan.kind == MediaPresentationKind.DIRECT_DOCUMENT:
            path = directory / f"{name}.pdf"
            subset = pdfium.PdfDocument.new()
            try:
                subset.import_pages(document, [page - 1 for page in pages])
                subset.save(path)
            finally:
                subset.close()
            return (MediaArtifactRef(path=str(path), media_type="application/pdf"),)
        raise _refusal(plan, "this presentation is not rendered from a PDF")
    finally:
        document.close()


def _page_image(
    document: pdfium.PdfDocument, page_number: int, directory: Path
) -> MediaArtifactRef:
    path = directory / f"page-{page_number}.png"
    page = document[page_number - 1]
    try:
        bitmap = page.render()
        try:
            bitmap.to_pil().save(path)
        finally:
            bitmap.close()
    finally:
        page.close()
    return MediaArtifactRef(path=str(path), media_type="image/png")


def _refusal(plan: MediaPresentationPlan, reason: str) -> MediaBoundaryError:
    return MediaBoundaryError(
        MediaProviderDiagnostic(
            location="render_presentation_artifacts",
            reason=reason,
            path=plan.source.path,
            expected_media_type=plan.output_media_type or plan.source.media_type,
            actual_media_type=plan.source.media_type,
            plan_kind=plan.kind,
        )
    )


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


def _pdf_text_to_markdown(
    filename: str, page_texts: tuple[tuple[int, str], ...]
) -> str:
    lines = [f"# {filename}", ""]
    for page_number, page_text in page_texts:
        lines.extend((f"## Page {page_number}", "", page_text.strip(), ""))
    return "\n".join(lines).rstrip() + "\n"


def render_presentation_artifacts(
    plan: MediaPresentationPlan,
) -> tuple[MediaArtifactRef, ...]:
    """Render one plan under its Task's runtime presentation root.

    The root is derived from the source's provenance path, which the Task
    workdir owns. A plan that cannot be rendered raises the media-boundary error
    every provider input assembler fails with.
    """

    if not Path(plan.source.source_path).is_absolute():
        raise _refusal(plan, "media source provenance must be an absolute path")
    artifact_root = runtime_media_presentations_root(
        _task_runtime_artifacts_root_for_media_path(plan.source.source_path)
    )
    try:
        cache_key = repr(
            (
                str(artifact_root.resolve()),
                _file_identity(Path(plan.source.path)),
                plan.model_dump_json(),
            )
        )
        return _renderings.join(
            cache_key, lambda: _rendered(cache_key, plan, artifact_root)
        )
    except (FileNotFoundError, pdfium.PdfiumError) as exc:
        raise _refusal(plan, str(exc)) from exc


def _rendered(
    cache_key: str, plan: MediaPresentationPlan, artifact_root: Path
) -> tuple[MediaArtifactRef, ...]:
    with _render_lock:
        artifacts = _retained_artifacts(cache_key)
        if artifacts is None:
            artifacts = _render(plan, artifact_root)
            _rendered_plans[cache_key] = (artifacts, _artifact_identities(artifacts))
            while len(_rendered_plans) > 128:
                _rendered_plans.popitem(last=False)
        return artifacts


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
    "PreparedMediaBytes",
    "media_input_ref",
    "prepare_media_bytes",
    "render_presentation_artifacts",
    "selects_the_whole_pdf",
]
