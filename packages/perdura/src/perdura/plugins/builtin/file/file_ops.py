"""File tools — complement to Python's built-in open().

show() inspects a source: `path=` or bytes as a file/image/PDF window, or a
positional Python value as a mailbox observation. `show` is a bare
top-level primitive (CAT-004), not `file.show()`; the internal kernel ops keep
their own names (`file.show`, `observation.show`) as implementation
identifiers, not Agent-facing calls.

show() reads the bytes, detects media or text, and records the read frame.
Images and PDFs return media-presentation ingredients; text returns the exact
decoded window content directly. An intercepted overwrite of bounded existing
bytes requires a version this Context has read, shown or successfully written.
Captured Python reads ground same-Step edits; known canonical path/byte versions
remain available across executions. A different current version must be read
before editing. Showing a file remains how its text, image or PDF reaches the
model; reading bytes in Python does not itself present their content to it.

Targeted text edits are ordinary Python: the sandbox interception layer
(`perdura.infra.runtime.sandbox.patches`) records every Python-level write as
a typed Operation directly, so no narrow-edit tool is needed to record one.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Protocol, runtime_checkable

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.show_operations import (
    FILE_SHOW_OPERATION,
    OBSERVATION_SHOW_OPERATION,
    SHOW_OPERATIONS,
)
from perdura.abi.execution.value_preview import python_value_text
from perdura.abi.json import JsonObject, is_boundary_path, project_boundary_path
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.bounds import DeclaredBound
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolGist,
    ToolTier,
)
from perdura.primitive import text
from perdura.primitive.durable_io import make_directories
from pydantic import BaseModel, ConfigDict


class ShowResult(BaseModel):
    """Public metadata returned by show() for any source.

    ``type`` says how the source was presented: ``text`` (paged file),
    ``media`` (image/PDF), or ``value`` (Python value as a mailbox
    observation). Text-like fields are filled for text/value; media fields are
    filled for text/media. Unused keys stay None/False.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str
    media_type: str | None = None
    filename: str | None = None
    page: int | None = None
    page_count: int | None = None
    text: str | None = None
    offset: int | None = None
    limit: int | None = None
    total: int | None = None
    truncated: bool = False
    next_offset: int | None = None


@runtime_checkable
class _RuntimeArtifactContext(Protocol):
    @property
    def media_inputs_root(self) -> str: ...


def _required_field[T](
    payload: JsonObject,
    key: str,
    expected_type: type[T],
    *,
    op: str = "show",
) -> T:
    """Read `key` from a show()/cite() reply, raising when it is absent or
    the wrong type instead of substituting an `or` default.

    show()'s own text already promises a window narrower than the whole
    file "states truncated=True, never silently"; the same rule applies to
    every field the Agent-facing result is built from (EMPTY-DISTINGUISHABLE-006).
    """

    if key not in payload:
        raise RuntimeError(f"{op}: response is missing required field {key!r}")
    value = payload[key]
    if not isinstance(value, expected_type):
        raise RuntimeError(
            f"{op}: field {key!r} must be {expected_type.__name__}, "
            f"got {type(value).__name__}"
        )
    return value


def _required_nullable_int(
    payload: JsonObject, key: str, *, op: str = "show"
) -> int | None:
    """Read a required integer field that may explicitly be ``None``."""

    if key not in payload:
        raise RuntimeError(f"{op}: response is missing required field {key!r}")
    value = payload[key]
    if value is not None and not isinstance(value, int):
        raise RuntimeError(
            f"{op}: field {key!r} must be int or None, got {type(value).__name__}"
        )
    return value


def _media_input_artifact_path(ctx: ISandboxCtx, raw: bytes) -> Path:
    """Persist agent-supplied bytes under the Run media inputs root so the kernel
    file.show op can
    read + record them like any other workdir file (the byte source is the
    agent's own value, so writing the artifact stays local). The runtime path
    is carried only by the concrete sandbox adapter and is not part of the
    Agent-facing ``ISandboxCtx`` contract.

    The artifact name carries no extension so the op's mime detection falls
    through magic bytes to the UTF-8 sniff (matching a raw-bytes source with no
    filename), instead of being misled by a synthetic ``.bin`` suffix.
    """
    if not isinstance(ctx, _RuntimeArtifactContext):
        raise RuntimeError(
            "file_ops._media_input_artifact_path: sandbox context does not expose "
            "the host-owned media inputs root; raw media cannot be persisted"
        )
    digest = hashlib.sha256(raw).hexdigest()
    artifact_dir = Path(ctx.media_inputs_root) / digest[:16]
    make_directories(artifact_dir)
    artifact_path = artifact_dir / "input"
    if not artifact_path.exists() or artifact_path.stat().st_size != len(raw):
        artifact_path.write_bytes(raw)
    return artifact_path


_SHOW_RESULT_SHAPE = (
    '{"type": str, "media_type": str | None, "filename": str | None, '
    '"page": int | None, "page_count": int | None, "text": str | None, '
    '"offset": int | None, "limit": int | None, "total": int | None, '
    '"truncated": bool, "next_offset": int | None}'
)


# ---------------------------------------------------------------------------
# show()
# ---------------------------------------------------------------------------


@builtin_tool(module="")
class ShowTool(Tool):
    """show() presents images, PDFs, and text. ``path=`` or raw bytes is a
    file/image/PDF window and the grounded-write gate. show(value) pages text
    as a contiguous observation.show page. The model receives what code shows
    once, with the result of that code.

    Name a file with ``path=`` under one of the current ``me`` filesystem
    capabilities, or positionally when it exists; pass raw bytes or any other
    value positionally. Exactly one source is given. MIME type is auto-detected from magic bytes;
    override with mime= if needed.

    images (image/*)        → media ref planned at the model input boundary
    PDFs (application/pdf)  → media ref planned at the model input boundary
    text (text/*)           → contiguous content page returned directly,
                               paginated via zero-based offset/limit

    Existing bounded bytes can be edited when this Context has read, shown or
    successfully written that canonical path/byte version, including Python
    reads in the same code and observations from earlier executions. Unknown
    current bytes must be read before an intercepted overwrite.
    """

    contract = tool_contract(
        name="show",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=SHOW_OPERATIONS,
        ),
        description=(
            "Present images, PDFs or text. A str or Path naming an existing file "
            "shows that file, as path= does; any other value shows as a page of "
            "derived text; raw bytes need mime=. An unsupported attachment yields "
            "a notice, not a read before overwrite. What code shows reaches the "
            "model once, with the result of that code; PDF page is 1-based, "
            "default 1, and only that page is sent. Text pages are contiguous, at "
            "most ${show_page_chars} characters; offset and limit count "
            "characters. The returned dict describes the page; see "
            "man('ShowResultDict')."
        ),
        signature=(
            "await show(source: object = None, *, "
            "path: str | os.PathLike[str] | None = None, "
            "mime: str | None = None, page: int = 1, "
            f"offset: int = 0, limit: int | None = None) -> {_SHOW_RESULT_SHAPE}"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        bounds=(DeclaredBound("show_page_chars", text, "SHOW_TEXT_WINDOW_CHARS"),),
        result_authority=MessageAuthority.EXTERNAL,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    def _named_file(self, source: object) -> str | None:
        """The name a positional source states, when a file of that name exists."""

        if isinstance(source, str):
            name = source
        elif is_boundary_path(source):
            name = project_boundary_path(source)
        else:
            return None
        if not name:
            return None
        # os.path.isfile answers False for a name the filesystem cannot hold.
        if not os.path.isfile(os.path.join(self._ctx.workdir or "", name)):
            return None
        return name

    async def __call__(
        self,
        source: object = None,
        *,
        path: str | os.PathLike[str] | None = None,
        mime: str | None = None,
        page: int = 1,
        offset: int = 0,
        limit: int | None = None,
    ) -> dict[str, object]:
        if (source is None) == (path is None):
            raise TypeError(
                "show: pass exactly one source -- a positional Python value or "
                "raw bytes, or path=<a str or path object> for a file; got "
                f"source={type(source).__name__}, path={path!r}"
            )
        if path is None and (named := self._named_file(source)) is not None:
            source, path = None, named
        if path is None and not isinstance(source, bytes):
            if mime is not None or page != 1:
                raise TypeError(
                    "show: mime and page apply only to show(path=...) and raw bytes. "
                    "show(value) accepts offset/limit for contiguous paging."
                )
            if not isinstance(offset, int):
                raise TypeError(f"offset must be an int, got {type(offset).__name__}")
            if offset < 0:
                raise ValueError(f"offset must be >= 0, got {offset}")
            if limit is not None:
                if not isinstance(limit, int):
                    raise TypeError(f"limit must be an int, got {type(limit).__name__}")
                if limit < 1:
                    raise ValueError(f"limit must be >= 1, got {limit}")
            text = python_value_text(source)
            shown = await self._ctx.sys_call(
                OBSERVATION_SHOW_OPERATION,
                {
                    "text": text,
                    "offset": offset,
                    "limit": limit,
                    "source_name": next(
                        (
                            name
                            for name, value in self._ctx.namespace_ref.items()
                            if name.isidentifier()
                            and not name.startswith("_")
                            and value is source
                        ),
                        None,
                    )
                    if self._ctx.namespace_ref is not None
                    else None,
                },
            )
            if not isinstance(shown, dict):
                raise RuntimeError(
                    f"show: expected dict result, got {type(shown).__name__}"
                )
            return ShowResult(
                type="value",
                text=_required_field(shown, "text", str),
                offset=_required_field(shown, "offset", int),
                limit=_required_field(shown, "limit", int),
                total=_required_field(shown, "total", int),
                truncated=_required_field(shown, "truncated", bool),
                next_offset=_required_nullable_int(shown, "next_offset"),
            ).model_dump()
        if not isinstance(page, int):
            raise TypeError(f"page must be an int, got {type(page).__name__}")
        if page < 1:
            raise ValueError(f"page must be >= 1, got {page}")
        if not isinstance(offset, int):
            raise TypeError(f"offset must be an int, got {type(offset).__name__}")
        if offset < 0:
            raise ValueError(f"offset must be >= 0, got {offset}")
        if limit is not None:
            if not isinstance(limit, int):
                raise TypeError(f"limit must be an int, got {type(limit).__name__}")
            if limit < 1:
                raise ValueError(f"limit must be >= 1, got {limit}")

        # source_path is the original agent-facing reference echoed in the
        # receipt and recorded on the file.show event so the presentation
        # projection can rebuild the media reference. A relative path= is
        # joined against this Task's workdir so file.show and grounded-write
        # grants key the real file.
        if path is not None:
            if isinstance(path, str):
                path_text = path
            elif is_boundary_path(path):
                path_text = project_boundary_path(path)
            else:
                path_text = ""
            if path_text == "":
                raise ValueError(
                    f"show: path must be a non-empty str or path object; path={path!r}"
                )
            if Path(path_text).is_absolute():
                source_path = request_path = path_text
            else:
                source_path = request_path = str(Path(self._ctx.workdir) / path_text)
        elif isinstance(source, bytes):
            source_path = ""
            request_path = str(_media_input_artifact_path(self._ctx, source))
        else:
            raise TypeError(
                "show: a call with neither path= nor raw bytes is a value show "
                "and was already answered above; "
                f"actual_type={type(source).__name__!r}"
            )

        # Single kernel crossing: file.show reads the bytes, detects the media
        # or text, records the read, and returns a receipt -- for text, the
        # windowed content itself; for media, the ingredients a later
        # presentation step plans from.
        show = await self._ctx.sys_call(
            FILE_SHOW_OPERATION,
            {
                "path": request_path,
                "page": page,
                "mime": mime or "",
                "offset": offset,
                "limit": limit,
                "source_path": source_path,
                "runtime_artifact": isinstance(source, bytes),
            },
        )
        if not isinstance(show, dict):
            raise RuntimeError(f"show: expected dict result, got {type(show).__name__}")
        kind = _required_field(show, "kind", str)
        media_type = _required_field(show, "media_type", str)
        filename = _required_field(show, "filename", str)

        if kind == "text":
            text = _required_field(show, "text", str)
            offset = _required_field(show, "offset", int)
            limit = _required_field(show, "limit", int)
            total = _required_field(show, "total", int)
            truncated = _required_field(show, "truncated", bool)
            return ShowResult(
                type="text",
                media_type=media_type,
                filename=filename,
                page=1,
                page_count=1,
                text=text,
                offset=offset,
                limit=limit,
                total=total,
                truncated=truncated,
                next_offset=_required_nullable_int(show, "next_offset"),
            ).model_dump()
        # page_count is only ever provided for kind="media" (the text branch
        # above never carries it); reading it here, not unconditionally
        # above, is what keeps this a required-field check rather than a
        # reintroduced silent default for the text kind.
        page_count = _required_field(show, "page_count", int)
        if media_type == "application/pdf":
            return ShowResult(
                type="media",
                media_type=media_type,
                filename=filename or "document.pdf",
                page=page,
                page_count=page_count,
            ).model_dump()
        return ShowResult(
            type="media",
            media_type=media_type,
            filename=filename,
            page=1,
            page_count=1,
        ).model_dump()
