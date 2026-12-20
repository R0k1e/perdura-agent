"""FileResource / FileDriver — named kernel-op file operations.

The file resource is one-shot: the only remaining crossing is the named,
typed kernel op `file.show`, dispatched via `sys_call`. There is no durable
handle, so the driver holds no fd state.

Ordinary Python writes (`open(..., "w")`, `Path.write_text`, `os.replace`,
etc.) no longer cross a named `file.*` kernel op at all: the W3c sandbox
interception layer (`perdura.infra.runtime.sandbox.patches`) records them as
typed write operations directly. There is no `file.read` or `file.replace`;
an Agent edits a file with ordinary Python.

  FileResource — resolves one path and executes typed operations.
  FileDriver   — KernelOpsDriver: parses args dict → typed Args dataclasses at
                 the kernel boundary, then delegates to FileResource.
"""

import asyncio
import codecs
import hashlib
import mimetypes
import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from loguru import logger
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import (
    FilesystemEntryPort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.file_io import FileIORequest
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue, validate_json_value
from perdura.abi.plugin.file_shown import FileShowDetection
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.implementation import (
    PluginImplementationReference,
    PluginImplementationResolver,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.media import (
    MediaBoundaryError,
    MediaPresentationKind,
    MediaProviderDiagnostic,
)
from perdura.abi.plugin.media_capabilities import MediaCapabilityRegistry
from perdura.abi.plugin.media_models import (
    MediaInputRef,
    MediaPlanningContext,
    MediaPresentationPlan,
)
from perdura.abi.plugin.media_planner import MediaPresentationPlanner
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.plugins.builtin.file.arg_types import (
    FileShowArgs,
)
from perdura.plugins.builtin.file.native_io import HostFileIO
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.text import page_text
from pydantic import BaseModel, ConfigDict, Field

# ── MIME helpers ──────────────────────────────────────────────────────────────

_BINARY_MIME_PREFIXES = ("image/", "video/", "audio/", "application/pdf")


def _is_binary_mime(mime_type: str) -> bool:
    return any(mime_type.startswith(p) for p in _BINARY_MIME_PREFIXES)


_CLASSIFY_DECODE_CHUNK_BYTES = 65_536


def _is_full_utf8_text(data: bytes) -> bool:
    """Decode all of `data` as UTF-8 without materializing the decoded text.

    A fixed-size prefix sniff can misclassify a decodable UTF-8 file whose
    multi-byte character straddles the sniff boundary. This decodes the whole
    candidate through an incremental decoder, chunk by chunk, discarding each
    chunk's decoded output immediately: the classification cost is bounded by
    the chunk size, not by holding a second full copy of the file as text.
    """

    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        for start in range(0, len(data), _CLASSIFY_DECODE_CHUNK_BYTES):
            decoder.decode(data[start : start + _CLASSIFY_DECODE_CHUNK_BYTES])
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


# ── show() media detection (kernel-side, over the file.show op) ────────────────

_MAGIC: list[tuple[bytes | None, bytes | None, str]] = [
    (b"\x89PNG\r\n\x1a\n", None, "image/png"),
    (b"\xff\xd8\xff", None, "image/jpeg"),
    (b"GIF87a", None, "image/gif"),
    (b"GIF89a", None, "image/gif"),
    (b"RIFF", b"WEBP", "image/webp"),
    (b"BM", None, "image/bmp"),
    (b"%PDF", None, "application/pdf"),
]


# Raster types are media only when ``_MAGIC`` proves them: a file named
# ``shot.png`` that is really text must not reach the provider as an image.
# SVG stays extension-trusted. A source published under one of them, by
# signature or by an explicit MIME, is also decoded first, so a rejected image
# never rewrites a stated capability.
_MAGIC_PROVEN_RASTER_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}
)


def _classify_source(
    path: str | None,
    data: bytes,
    *,
    mime_hint: str | None = None,
) -> tuple[bool, str]:
    """Classify one file.show source as text or binary, content-first.

    An explicit MIME hint is retained as the published label, but is not
    treated as proof that the bytes are media. Known binary families
    (image/video/audio/pdf) remain media; ``text/*`` remains a strict UTF-8
    text request; every other explicit family is classified from the bytes.
    Without a hint, magic bytes and known binary extension families retain
    their existing precedence, except that a raster image extension is never
    trusted without its magic signature; it defers to UTF-8 content like every
    other extension guess, and its raster label is dropped. The directory
    listing label is not a file hint: file bytes cannot be published under it.
    Returns (is_text, media_type).
    """
    if mime_hint == DIRECTORY_SHOW_MEDIA_TYPE:
        mime_hint = None
    if mime_hint:
        if mime_hint.startswith("text/"):
            return True, mime_hint
        if _is_binary_mime(mime_hint):
            return False, mime_hint
        if not _is_full_utf8_text(data):
            return False, mime_hint
        return True, mime_hint

    for prefix, mid, mime in _MAGIC:
        if prefix and not data[: len(prefix)] == prefix:
            continue
        if mid and data[8 : 8 + len(mid)] != mid:
            continue
        return False, mime

    guessed = mimetypes.guess_type(path)[0] if path else None
    if guessed in _MAGIC_PROVEN_RASTER_MIMES:
        guessed = None
    if guessed is not None and _is_binary_mime(guessed):
        return False, guessed

    if not _is_full_utf8_text(data):
        return False, guessed or "application/octet-stream"
    return True, guessed or "text/plain"


@runtime_checkable
class PdfDocuments(Protocol):
    def pdf_page_count(self, raw: bytes, filename: str) -> int: ...


PDF_DOCUMENTS = PluginImplementationReference(
    plugin=plugin_name("tool-file"),
    module="perdura.plugins.builtin.file.pdf_document",
    interface=PdfDocuments,
)


@runtime_checkable
class RasterImages(Protocol):
    def raster_decode_failure(self, raw: bytes) -> str | None: ...


RASTER_IMAGES = PluginImplementationReference(
    plugin=plugin_name("tool-file"),
    module="perdura.plugins.builtin.file.raster_image",
    interface=RasterImages,
)


def unattachable_show_text(media_type: str) -> str:
    return (
        f"The active model cannot attach media_type {media_type!r}. "
        "No content from this file is included."
    )


def is_unattachable_show_result(value: object) -> bool:
    """True when a show dict is the unattachable sentence and not a text file."""
    if not isinstance(value, dict):
        return False
    media_type = value.get("media_type")
    text = value.get("text")
    if (
        not isinstance(media_type, str)
        or media_type.startswith("text/")
        or not isinstance(text, str)
        or text != unattachable_show_text(media_type)
    ):
        return False
    presented = value.get("kind")
    if presented is None:
        presented = value.get("type")
    return presented == "text"


def is_directory_show_result(value: object) -> bool:
    """True when a show dict is the one-level directory listing.

    The listing is text and publishes no shown fact. Admission matches this
    media type only, so a text file page is not admitted beside its fact.
    """

    if not isinstance(value, dict):
        return False
    if value.get("media_type") != DIRECTORY_SHOW_MEDIA_TYPE:
        return False
    if not isinstance(value.get("text"), str):
        return False
    presented = value.get("kind")
    if presented is None:
        presented = value.get("type")
    return presented == "text"


def _unattachable_show_dict(
    *,
    media_type: str,
    resolved_path: str,
    filename: str,
    sha256: str,
) -> dict[str, object]:
    page = page_text(unattachable_show_text(media_type))
    return {
        "kind": "text",
        "media_type": media_type,
        "resolved_path": resolved_path,
        "filename": filename,
        "sha256": sha256,
        "observed_content": False,
        "text": page.text,
        "offset": page.offset,
        "limit": page.limit,
        "total": page.total,
        "truncated": page.truncated,
        "next_offset": page.next_offset,
    }


DIRECTORY_SHOW_ENTRY_LIMIT = 32
DIRECTORY_SHOW_MEDIA_TYPE = "inode/directory"


def _directory_entry_line(name: str, kind: str, size: int | None) -> str:
    if kind == "file":
        if size is None:
            raise ValueError(
                "driver.py:_directory_entry_line: a file entry has no size; "
                f"name={name!r}"
            )
        return f"{name} file {size}"
    return f"{name} {kind}"


async def _classify_directory_child(
    directory: Path, name: str, ctx: StepKernelCtx
) -> tuple[str, int | None]:
    """Read one child's metadata without retaining the parent's policy hold."""
    try:
        target = await ctx.prepare_file_service_target(
            str(directory / name),
            required_access=FileAccess.READ_ONLY,
            follow_final_symlink=False,
        )
    except (FileNotFoundError, NotADirectoryError):
        return "other", None
    try:
        async with ctx.admit_filesystem_route(
            target, required_access=FileAccess.READ_ONLY
        ) as route:
            with target.borrow_descriptor(route) as descriptor:
                metadata = os.fstat(descriptor)
            if stat.S_ISDIR(metadata.st_mode):
                return "directory", None
            if stat.S_ISREG(metadata.st_mode):
                return "file", metadata.st_size
            if stat.S_ISLNK(metadata.st_mode):
                return "symlink", None
            return "other", None
    finally:
        target.close()


async def _directory_listing_text(
    directory: Path,
    names: tuple[str, ...],
    ctx: StepKernelCtx,
) -> str:
    """One level of names in code-point order, then a count of the rest.

    The order is so two shows of one directory agree. It does not rank
    entries. Children of a kept directory are not read, and entries past
    the cap are counted without being classified.
    """

    kept = names[:DIRECTORY_SHOW_ENTRY_LIMIT]
    lines: list[str] = []
    for name in kept:
        kind, size = await _classify_directory_child(directory, name, ctx)
        lines.append(_directory_entry_line(name, kind, size))
    remainder = len(names) - len(kept)
    if remainder:
        lines.append(f"{remainder} not listed")
    return "\n".join(lines)


def _plan_media_presentation(
    *,
    ctx: StepKernelCtx,
    path: str,
    filename: str,
    media_type: str,
    sha256: str,
    page: int,
    page_count: int,
) -> MediaPresentationPlan:
    """Plan media against the active provider. A missing model still raises."""

    selected_model = ctx.active_model_metadata
    if not isinstance(selected_model, SelectedProviderModelMetadata):
        raise MediaBoundaryError(
            MediaProviderDiagnostic(
                location="FileResource._plan_media_presentation",
                reason="active provider/model capability is unavailable",
                path=path,
                expected_media_type=media_type,
                actual_media_type=media_type,
                plan_kind=MediaPresentationKind.UNSUPPORTED,
            )
        )
    active_model = selected_model.configuration
    capability = ctx.resolve_provider_capability(active_model.provider)
    registry = MediaCapabilityRegistry.from_capabilities(
        active_model.provider,
        () if capability is None else capability.media_capabilities_for(active_model),
    )
    plan = MediaPresentationPlanner(registry).plan(
        MediaInputRef(
            path=path,
            filename=filename,
            media_type=media_type,
            sha256=sha256,
            source_path=path,
            page=page,
            page_count=page_count,
        ),
        MediaPlanningContext(
            provider=active_model.provider,
            model=active_model.model_name,
        ),
    )
    return plan


# ── FileResource ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _ShowSource:
    raw: bytes
    is_text: bool
    media_type: str
    resolved: str
    filename: str
    sha256: str
    page_count: int
    attachable: bool


class FileResource:
    """Resolves one file path and executes typed read-only operations.

    Created per kernel op by FileDriver; holds no fd or durable state.
    """

    def __init__(
        self, path: Path, *, implementations: PluginImplementationResolver
    ) -> None:
        self._path = path
        self._implementations = implementations

    @property
    def path(self) -> Path:
        return self._path

    async def handle_show(
        self, args: FileShowArgs, ctx: StepKernelCtx, *, source: FilesystemTargetPort
    ) -> dict[str, object]:
        """Present one path.

        A directory is listed one level deep and returned as text before any
        byte read. That listing publishes no shown fact and does not count as
        a file show. For binary media (images, PDFs), returns the typed
        ingredients (detected media type, sha256, page count) so the sandbox
        ``file.show`` tool can build the media reference locally; capability
        planning runs before the shown fact is published. An unsupported plan
        returns text and publishes no fact. The byte read and
        the read-frame record cross the kernel here. For text, UTF-8 decodes
        and pages the content per ``page_text`` (raising unchanged for a
        genuine decode failure -- this method does not widen that boundary),
        returning it directly: ``file.show`` is the sole typed,
        Operation-authority-joined way an Agent's own code observes file
        content, for both media and text.
        """

        directory_text: str | None = None
        directory_names: tuple[str, ...] | None = None
        raw = b""
        async with ctx.admit_filesystem_route(
            source, required_access=FileAccess.READ_ONLY
        ) as route:
            resolved = source.canonical_path
            with source.borrow_descriptor(route) as descriptor:
                information = os.fstat(descriptor)
            if stat.S_ISDIR(information.st_mode):
                if args.page != 1:
                    raise ValueError("page is only supported for PDF files")
                with source.open_descriptor(
                    route, os.O_RDONLY | os.O_DIRECTORY
                ) as directory:
                    with os.scandir(directory) as entries:
                        directory_names = tuple(sorted(entry.name for entry in entries))
            else:
                raw = source.read_bytes(route, limit=sys.maxsize)

        if directory_names is not None:
            directory_text = await _directory_listing_text(
                self._path, directory_names, ctx
            )

        def _load_show_source() -> _ShowSource:
            is_text, detected = _classify_source(
                str(self._path), raw, mime_hint=args.mime or None
            )
            if detected != "application/pdf" and args.page != 1:
                raise ValueError("page is only supported for PDF files")
            filename = self._path.name
            sha256 = hashlib.sha256(raw).hexdigest()
            page_count = 1
            if detected == "application/pdf":
                page_count = self._implementations.resolve(
                    PDF_DOCUMENTS
                ).pdf_page_count(raw, filename or "document.pdf")
                if args.page > page_count:
                    raise ValueError(
                        f"PDF page out of range: page={args.page}, page_count={page_count}, "
                        f"filename={filename!r}"
                    )
            attachable = True
            if not is_text and not detected.startswith("text/"):
                plan = _plan_media_presentation(
                    ctx=ctx,
                    path=resolved,
                    filename=filename,
                    media_type=detected,
                    sha256=sha256,
                    page=args.page,
                    page_count=page_count,
                )
                attachable = plan.kind is not MediaPresentationKind.UNSUPPORTED
            if attachable and detected in _MAGIC_PROVEN_RASTER_MIMES:
                self._prove_raster_decodes(raw, path=resolved, media_type=detected)
            return _ShowSource(
                raw,
                is_text,
                detected,
                resolved,
                filename,
                sha256,
                page_count,
                attachable,
            )

        loaded = (
            directory_text
            if directory_text is not None
            else await asyncio.to_thread(_load_show_source)
        )
        if isinstance(loaded, str):
            page = page_text(loaded, offset=args.offset, limit=args.limit)
            filename = self._path.name
            logger.debug(
                f"[file] show path={self._path!r} "
                f"media_type={DIRECTORY_SHOW_MEDIA_TYPE!r} context_id={ctx.context_id} run_id={ctx.run_id}"
            )
            return {
                "kind": "text",
                "media_type": DIRECTORY_SHOW_MEDIA_TYPE,
                "resolved_path": resolved,
                "filename": filename,
                "observed_content": False,
                "text": page.text,
                "offset": page.offset,
                "limit": page.limit,
                "total": page.total,
                "truncated": page.truncated,
                "next_offset": page.next_offset,
            }
        raw = loaded.raw
        detected = loaded.media_type
        resolved = loaded.resolved
        filename = loaded.filename
        logger.debug(
            f"[file] show path={self._path!r} media_type={detected!r} context_id={ctx.context_id} run_id={ctx.run_id}"
        )
        if loaded.is_text:
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise OperationRefused(
                    "file.show: this text file is not valid UTF-8; decode its "
                    "bytes yourself.",
                    details={"path": str(self._path), "media_type": detected},
                ) from exc
            sha256 = loaded.sha256
            page = page_text(decoded, offset=args.offset, limit=args.limit)
            await ctx.publish_file_shown(
                FileShowDetection(
                    path=resolved,
                    filename=filename,
                    media_type=detected,
                    sha256=sha256,
                    page=1,
                    page_count=1,
                    text=page.text,
                    offset=page.offset,
                    limit=page.limit,
                    total=page.total,
                    truncated=page.truncated,
                    next_offset=page.next_offset,
                ),
                content=raw,
            )
            return {
                "kind": "text",
                "media_type": detected,
                "resolved_path": resolved,
                "filename": filename,
                "sha256": sha256,
                # The whole-file byte count sha256 was computed over, read by
                # grounded_write_gate._show_content_hash against the same
                # capture threshold_bytes bound the write side applies
                # (STATED-GUARANTEE-003), so a grant is never projected for a
                # path the write side could never re-read to verify it.
                "content_bytes": len(raw),
                "text": page.text,
                "offset": page.offset,
                "limit": page.limit,
                "total": page.total,
                "truncated": page.truncated,
                "next_offset": page.next_offset,
            }
        sha256 = loaded.sha256
        page_count = loaded.page_count
        if not loaded.attachable:
            return _unattachable_show_dict(
                media_type=detected,
                resolved_path=resolved,
                filename=filename,
                sha256=sha256,
            )
        await ctx.publish_file_shown(
            FileShowDetection(
                path=resolved,
                filename=filename,
                media_type=detected,
                sha256=sha256,
                page=args.page,
                page_count=page_count,
            ),
            content=raw,
        )
        return {
            "kind": "media",
            "media_type": detected,
            "resolved_path": resolved,
            "filename": filename,
            "sha256": sha256,
            "page_count": page_count,
        }

    def _prove_raster_decodes(self, raw: bytes, *, path: str, media_type: str) -> None:
        """Refuse a raster source that does not decode, before any fact exists.

        An image that does not decode is refused here rather than published
        and then rejected by the provider with every request that carries it.
        """
        failure = self._implementations.resolve(RASTER_IMAGES).raster_decode_failure(
            raw
        )
        if failure is None:
            return
        raise MediaBoundaryError(
            MediaProviderDiagnostic(
                location="FileResource._prove_raster_decodes",
                reason=failure,
                path=path,
                expected_media_type=media_type,
                actual_media_type="application/octet-stream",
                plan_kind=MediaPresentationKind.UNSUPPORTED,
            )
        )


# ── FileDriver — KernelOpsDriver ──────────────────────────────────────────────


class PreparedFileShow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    source_path: str
    page: int = Field(default=1, ge=1)
    mime: str = ""
    offset: int = 0
    limit: int | None = None
    runtime_artifact: bool = False


class PreparedObservationShow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    source_name: str | None = None
    offset: int = 0
    limit: int | None = None


class FileDriver:
    """KernelOpsDriver that installs the named `file.*` kernel ops.

    Parses the op's args dict → typed `FileShowArgs` at the kernel boundary
    (the single validation point, CLAUDE.md §2), then delegates to
    FileResource.
    """

    def __init__(self, *, implementations: PluginImplementationResolver) -> None:
        self._implementations = implementations
        self._native_io = HostFileIO()

    async def open_context(self, context_id: ContextId) -> None:
        return None

    async def release_context(self, context_id: ContextId) -> None:
        self._native_io.release(context_id)

    async def release_run(self, context_id: ContextId, run_id: RunId) -> None:
        self._native_io.release(context_id, run_id)

    async def release_process(self, context_id: ContextId) -> None:
        self._native_io.release_code(context_id)

    async def shutdown(self) -> None:
        self._native_io.close()

    async def _op_python_io(
        self, args: dict[str, object], ctx: StepKernelCtx
    ) -> JsonValue:
        return await self._execute_python_io(FileIORequest.model_validate(args), ctx)

    async def _execute_python_io(
        self, request: FileIORequest, ctx: StepKernelCtx
    ) -> JsonValue:
        try:
            return await self._native_io.execute(request, ctx)
        except PermissionError:
            raise
        except OSError as error:
            return {"errno": error.errno, "message": error.strerror}

    async def _prepare_python_io(
        self, args: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._native_io.prepare(FileIORequest.model_validate(args), ctx)

    async def _prepare_show(
        self, args: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_show_input(
            PreparedFileShow.model_validate(args), ctx
        )

    async def _prepare_show_input(
        self, request: PreparedFileShow, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        resource = await self._resolve_resource(
            request.path, ctx, allow_media_input=request.runtime_artifact
        )
        try:
            source = await ctx.prepare_file_service_target(
                request.path, required_access=FileAccess.READ_ONLY
            )
            target: FilesystemEntryPort = source
        except FileNotFoundError:
            source = None
            target = await ctx.prepare_file_service_creation(
                request.path, required_access=FileAccess.READ_ONLY
            )
        try:
            admission = await ctx.admit_filesystem(
                target, required_access=FileAccess.READ_ONLY
            )
            owner = (ctx.instance_id, ctx.context_id, ctx.run_id, ctx.operation_id)

            async def invoke(
                value: PreparedFileShow, current: StepKernelCtx
            ) -> JsonValue:
                if (
                    current.instance_id,
                    current.context_id,
                    current.run_id,
                    current.operation_id,
                ) != owner:
                    raise PermissionError("Prepared show belongs to another invocation")
                if source is None:
                    async with current.admit_filesystem_route(
                        target, required_access=FileAccess.READ_ONLY
                    ):
                        requested = Path(value.path)
                        workspace = current.workdir
                        relative = (
                            requested.relative_to(workspace)
                            if workspace is not None
                            and requested.is_relative_to(workspace)
                            else requested.name
                        )
                        raise FileNotFoundError(
                            f"show: no file {str(relative)!r} in me.workspace."
                        )
                result = await resource.handle_show(
                    FileShowArgs.from_dict(value.model_dump(mode="json")),
                    current,
                    source=source,
                )
                return validate_json_value(
                    result, location="FileDriver.file.show.result"
                )

            return PreparedEffect(
                provider_input=request,
                _execute=invoke,
                requirements=(admission.requirement,),
                ownership=ctx.filesystem_ownership,
                refusal_aliases=((admission.requirement, admission.refusal_aliases),),
                _close=target.close,
            )
        except BaseException:
            target.close()
            raise

    async def _prepare_observation(
        self, args: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return PreparedEffect(
            provider_input=PreparedObservationShow.model_validate(args),
            _execute=self._execute_observation,
            requirements=(),
        )

    async def _execute_observation(
        self, request: PreparedObservationShow, ctx: StepKernelCtx
    ) -> JsonValue:
        return validate_json_value(
            await self._op_show_value(request.model_dump(mode="json"), ctx),
            location="FileDriver.observation.show.result",
        )

    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return [
            kernel_op(
                "file.python_io",
                cls._op_python_io,
                ceiling=SyscallCeiling.STEP,
                prepare=KernelPreparationBinding(
                    cls._prepare_python_io, owner_type=cls
                ),
            ),
            kernel_op(
                "file.show",
                cls._op_show,
                prepare=KernelPreparationBinding(cls._prepare_show, owner_type=cls),
                # Reads the file and renders a page of it: a PDF page or an
                # image costs more than a local state read.
                ceiling=SyscallCeiling.SETTLE,
            ),
            kernel_op(
                "observation.show",
                cls._op_show_value,
                prepare=KernelPreparationBinding(
                    cls._prepare_observation, owner_type=cls
                ),
                ceiling=SyscallCeiling.LOCAL,
            ),
        ]

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def _resolve_resource(
        self,
        path: str,
        ctx: StepKernelCtx,
        *,
        allow_media_input: bool = False,
    ) -> FileResource:
        requested = Path(path)
        if not requested.is_absolute():
            raise ValueError("File operations require an absolute Task path")
        if allow_media_input:
            media_inputs_root = ctx.media_inputs_root
            if ".." in requested.parts or not requested.is_relative_to(
                media_inputs_root
            ):
                raise PermissionError(
                    "driver.py:FileDriver._resolve_resource: internal media "
                    "input path escaped its root; "
                    f"path={path!r} "
                    f"media_inputs_root={str(media_inputs_root)!r}"
                )
        logger.debug(
            f"[file] requested path={requested!r} context_id={ctx.context_id} run_id={ctx.run_id}"
        )
        return FileResource(requested, implementations=self._implementations)

    async def _op_show(self, args: dict[str, object], ctx: StepKernelCtx) -> JsonValue:
        prepared = await self._prepare_show_input(
            PreparedFileShow.model_validate(args), ctx
        )
        try:
            await ctx.require_permissions(
                prepared.requirements,
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                refusal_aliases=prepared.refusal_aliases,
            )
            return validate_json_value(
                await prepared.invoke(ctx), location="FileDriver.file.show.result"
            )
        finally:
            prepared.close()

    async def _op_show_value(
        self, args: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        text = args.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("observation.show: text must be a non-empty string")
        if "preview" in args:
            raise ValueError("observation.show: preview is not a supported field")
        raw_offset = args.get("offset", 0)
        raw_limit = args.get("limit")
        if not isinstance(raw_offset, int):
            raise ValueError("observation.show: offset must be an int")
        if raw_limit is not None and not isinstance(raw_limit, int):
            raise ValueError("observation.show: limit must be an int or None")
        page = page_text(text, offset=raw_offset, limit=raw_limit)
        source_name = args.get("source_name")
        await ctx.publish_observation_shown(
            ObservationShownFact(
                source_name=source_name if isinstance(source_name, str) else None,
                text=text,
                offset=page.offset,
                limit=page.limit,
                total=page.total,
                truncated=page.truncated,
                next_offset=page.next_offset,
            )
        )
        return {
            "type": "value",
            "text": page.text,
            "offset": page.offset,
            "limit": page.limit,
            "total": page.total,
            "truncated": page.truncated,
            "next_offset": page.next_offset,
        }
