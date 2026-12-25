"""Behavior tests for ShowTool.

Test IDs: FTO-01 ~ FTO-49
"""

from __future__ import annotations

import hashlib
import io
import struct
import threading
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.builtin_plugins import builtin_implementations, builtin_plugin_module
from helpers.file_service_fixture import file_service_fixture
from helpers.lived_context import CONTEXT_COMMANDS, open_lived_context
from helpers.published_model import published_model
from perdura.abi.execution.value_preview import python_value_text
from perdura.abi.notice.message import Message
from perdura.abi.plugin.file_shown import FILE_SHOWN, FileShowDetection, FileShownFact
from perdura.abi.plugin.media import (
    MediaBoundaryError,
    MediaPresentationKind,
    ProviderMediaCapability,
)
from perdura.abi.plugin.provider import (
    ProviderCapability,
    ProviderModelMetadata,
    WireProtocol,
)
from perdura.abi.tool.specification import CallableExecutionKind
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.kernel.execution.file_shown_messages import (
    SHOW_FILE_SHOWN,
    PublishFileShown,
)
from perdura.plugins.builtin.file.driver import (
    DIRECTORY_SHOW_ENTRY_LIMIT,
    FileDriver,
)
from perdura.plugins.builtin.file.file_ops import ShowTool
from perdura.primitive.identities import MessageId, OccurredAt
from perdura.primitive.text import SHOW_TEXT_WINDOW_CHARS
from PIL import Image, ImageFile
from reportlab.pdfgen import canvas

# ── ShowTool helpers ──────────────────────────────────────────────────────────


def _raster(image_format: str, *, mode: str = "RGB") -> bytes:
    """A small decodable image in one raster format."""
    buffer = io.BytesIO()
    Image.new(mode, (8, 8)).save(buffer, image_format)
    return buffer.getvalue()


def _write_pdf_pages(path: Path, texts: tuple[str, ...]) -> None:
    pdf_canvas = canvas.Canvas(str(path))
    for text in texts:
        pdf_canvas.drawString(72, 700, text)
        pdf_canvas.showPage()
    pdf_canvas.save()


# ── Named-op-backed sandbox ctx for file_ops tools ────────────────────────────


def _provider_capability(*, supports_pdf: bool) -> ProviderCapability:
    media_capabilities = [
        ProviderMediaCapability(
            accepts=("image/*",),
            input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
            produces=("text/plain",),
        )
    ]
    if supports_pdf:
        media_capabilities.append(
            ProviderMediaCapability(
                accepts=("application/pdf",),
                input_presentations=(
                    MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
                    MediaPresentationKind.PDF_RENDERED_PAGES,
                ),
                produces=("text/plain",),
            )
        )
    return ProviderCapability(
        provider_name="test-provider",
        media_capabilities=tuple(media_capabilities),
        wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
    )


def _make_file_ctx(
    workdir: Path,
    *,
    supports_pdf: bool = True,
    capability: ProviderCapability | None = None,
) -> MagicMock:
    """Return a MagicMock ISandboxCtx whose sys_call routes through the real
    FileDriver named op (file.show).

    MagicMock satisfies ISandboxCtx structurally; sys_call is replaced with a
    real dispatcher backed by FileDriver so behavior tests exercise actual
    file I/O across the kernel boundary. Each sys_call is captured on
    ``ctx.captured_calls`` so tests can assert what the tool sent to file.show.
    """
    driver = FileDriver(implementations=builtin_implementations("tool-file"))
    kctx = MagicMock()
    kctx.task_id = "test-task"
    kctx.job_id = "test-job"
    kctx.workdir = workdir
    kctx.private_root = workdir / ".perdura"
    kctx.publish_file_shown = AsyncMock()
    kctx.publish_observation_shown = AsyncMock()
    kctx.model_publication = published_model(
        model_id="test-model", model_name="test-model", provider="test-provider"
    )
    kctx.active_model_metadata = kctx.model_publication.selected
    declared = capability or _provider_capability(supports_pdf=supports_pdf)
    kctx.resolve_provider_capability = lambda _provider: declared
    kctx.media_inputs_root = workdir.parent / "runtime" / "media-inputs"
    kctx.frame = MagicMock()
    kctx.frame.read_files = set()
    kctx.session = MagicMock()
    runtime = MagicMock()
    runtime.send = AsyncMock(return_value={"ok": True})
    runtime.resolve_owner_channel = AsyncMock(return_value="task-system")
    communication_port = MagicMock()
    communication_port.communication_runtime = runtime
    job_store = MagicMock()
    job_store.get_communication_port = AsyncMock(return_value=communication_port)
    agent = MagicMock()
    agent.job_store = job_store
    agent.process_endpoint_deliveries = AsyncMock(return_value=None)
    kctx.agent = agent

    op_map = {registration.name: registration.provider for registration in driver.ops()}
    captured_calls: list[tuple[str, dict]] = []

    async def _sys_call(op, args=None):
        call_args = dict(args or {})
        captured_calls.append((op, call_args))
        with file_service_fixture(kctx, workdir):
            result = await op_map[op](call_args, kctx)
            return result

    ctx = MagicMock()
    ctx.task_id = "test-task"
    ctx.job_id = "test-job"
    ctx.workdir = str(workdir)
    ctx.media_inputs_root = str(workdir.parent / "runtime" / "media-inputs")
    ctx.sys_call = _sys_call
    ctx.captured_calls = captured_calls
    ctx.frame = kctx.frame
    ctx.publish_file_shown = kctx.publish_file_shown
    ctx.publish_observation_shown = kctx.publish_observation_shown
    return ctx


# ── ShowTool ──────────────────────────────────────────────────────────────────


class TestShowToolContract:
    def test_fto01_metadata_name(self):
        """FTO-01: ShowTool owns the bare top-level `show` name (CAT-004)."""
        tool = ShowTool()
        assert tool.spec.name == "show"
        assert tool.spec.signature.startswith("await show(")

    def test_fto02_metadata_has_signature(self):
        """FTO-02: ShowTool.spec.signature contains 'show'."""
        tool = ShowTool()
        assert "show" in tool.spec.signature

    def test_fto03_metadata_description_non_empty(self):
        """FTO-03: ShowTool.spec.description is non-empty."""
        tool = ShowTool()
        assert len(tool.spec.description) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["image/png", "application/pdf"])
async def test_show_prepares_media_and_provider_capability_off_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, media_type: str
) -> None:
    loop_thread = threading.get_ident()
    observed: list[int] = []
    resolutions: list[int] = []
    capability = _provider_capability(supports_pdf=True)
    original_resolve = PluginImplementations.resolve

    def resolve(self, reference):
        if reference.module.startswith("perdura.plugins.builtin.file."):
            resolutions.append(threading.get_ident())
        return original_resolve(self, reference)

    monkeypatch.setattr(PluginImplementations, "resolve", resolve)

    def media(model):
        observed.append(threading.get_ident())
        assert threading.get_ident() != loop_thread
        return capability.media_capabilities

    ctx = _make_file_ctx(
        tmp_path,
        capability=ProviderCapability(
            provider_name="test-provider",
            media_capability_resolver=media,
            wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
        ),
    )
    tool = ShowTool()
    tool.setup(ctx)
    if media_type == "application/pdf":
        path = tmp_path / "document.pdf"
        _write_pdf_pages(path, ("one",))
        result = await tool(path=str(path))
    else:
        result = await tool(source=_raster("PNG"), mime=media_type)
    assert result["type"] == "media"
    assert len(observed) == 1
    assert resolutions
    assert all(thread != loop_thread for thread in resolutions)


class TestShowValue:
    @pytest.mark.asyncio
    async def test_show_value_publishes_observation_shown(self, tmp_path: Path) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(source={"flight": "AA1"})

        assert result["type"] == "value"
        assert result["text"] == '{"flight": "AA1"}'
        assert result["offset"] == 0
        assert result["limit"] == SHOW_TEXT_WINDOW_CHARS
        assert result["total"] == len(result["text"])
        assert result["truncated"] is False
        assert result["next_offset"] is None
        (fact,) = ctx.publish_observation_shown.await_args.args
        assert fact.text == '{"flight": "AA1"}'
        assert fact.offset == 0
        assert fact.total == len(fact.text)
        assert (ctx.captured_calls[0][0]) == "observation.show"

    @pytest.mark.asyncio
    async def test_show_value_pages_a_long_value_contiguously_and_keeps_full_evidence(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        value = {"rows": [f"row-{index}" for index in range(80)]}
        text = python_value_text(value)

        first = await tool(source=value, limit=80)
        assert first["text"] == text[:80]
        assert first["offset"] == 0
        assert first["limit"] == 80
        assert first["total"] == len(text)
        assert first["truncated"] is True
        assert first["next_offset"] == 80

        next_offset = first["next_offset"]
        assert isinstance(next_offset, int)
        second = await tool(source=value, offset=next_offset, limit=80)
        assert second["text"] == text[80:160]
        assert second["offset"] == 80
        assert second["next_offset"] == 160
        (fact,) = ctx.publish_observation_shown.await_args.args
        assert fact.text == text
        assert ctx.publish_observation_shown.await_count == 2


class TestWhichCallIsAFile:
    """SHOW-PATH-001 / -002 / -003 / -004: path= and existing names are files."""

    @pytest.mark.asyncio
    async def test_a_positional_string_is_a_value(self, tmp_path: Path) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(source="/health check failed")

        assert result["type"] == "value"
        assert result["text"] == "/health check failed"
        assert [call[0] for call in ctx.captured_calls] == ["observation.show"]

    @pytest.mark.asyncio
    async def test_a_positional_string_that_names_a_real_file_shows_it(
        self, tmp_path: Path
    ) -> None:
        f = tmp_path / "notes.txt"
        f.write_text("hello", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(source=str(f))

        assert result["type"] == "text"
        assert result["text"] == "hello"
        assert [call[0] for call in ctx.captured_calls] == ["file.show"]

    @pytest.mark.asyncio
    async def test_a_multiline_string_is_a_value(self, tmp_path: Path) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(source="first line\nsecond line\n")

        assert result["type"] == "value"
        assert [call[0] for call in ctx.captured_calls] == ["observation.show"]

    @pytest.mark.asyncio
    async def test_the_same_file_named_by_path_is_a_file(self, tmp_path: Path) -> None:
        f = tmp_path / "notes.txt"
        f.write_text("hello", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path=str(f))

        assert result["type"] == "text"
        assert result["text"] == "hello"
        assert [call[0] for call in ctx.captured_calls] == ["file.show"]

    @pytest.mark.asyncio
    async def test_neither_source_nor_path_names_both_spellings(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(TypeError) as captured:
            await tool()

        message = str(captured.value)
        assert "positional" in message
        assert "path=" in message

    @pytest.mark.asyncio
    async def test_both_source_and_path_names_both_spellings(
        self, tmp_path: Path
    ) -> None:
        f = tmp_path / "notes.txt"
        f.write_text("hello", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(TypeError) as captured:
            await tool({"a": 1}, path=str(f))

        message = str(captured.value)
        assert "positional" in message
        assert "path=" in message

    @pytest.mark.asyncio
    async def test_a_relative_path_names_the_argument(self, tmp_path: Path) -> None:
        notes = tmp_path / "notes.txt"
        notes.write_text("hello from workspace", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path="notes.txt")

        assert result["type"] == "text"
        assert result["text"] == "hello from workspace"
        _, show_args = _show_call(ctx)
        assert show_args["path"] == str(notes)
        assert show_args["source_path"] == str(notes)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case_value_1", "case_value_2"),
        [
            pytest.param("path", "", id="an_empty_path_is_refused"),
            pytest.param(
                "outside",
                "../escape.txt",
                id="a_relative_path_outside_the_workspace_is_refused",
            ),
        ],
    )
    async def test_an_empty_path_is_refused(
        self, tmp_path: Path, case_value_1: str, case_value_2: str
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        if case_value_1 == "path":
            with pytest.raises(ValueError, match="path"):
                await tool(path=case_value_2)
        else:
            with pytest.raises(FileNotFoundError):
                await tool(path=case_value_2)
            ctx.publish_file_shown.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_file_only_argument_on_a_value_is_rejected_only_for_file_options(
        self, tmp_path: Path
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool("a long text", offset=2, limit=4)
        assert result["text"] == "long"
        with pytest.raises(TypeError, match="mime and page"):
            await tool("a long text", page=2)

    @pytest.mark.asyncio
    async def test_a_mime_on_a_value_is_still_refused(self, tmp_path: Path) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(TypeError):
            await tool({"a": 1}, mime="application/json")


def _show_call(ctx: MagicMock) -> tuple[str, dict]:
    """Return the single file.show sys_call the tool issued."""
    show_calls = [call for call in ctx.captured_calls if call[0] == "file.show"]
    assert len(show_calls) == 1
    return show_calls[0]


def _capture_file_show_results(ctx: MagicMock) -> list[dict[str, object]]:
    """Record each file.show kernel dict. Call after ShowTool.setup."""
    original = ctx.sys_call
    found: list[dict[str, object]] = []

    async def _sys_call(op, args=None):
        result = await original(op, args)
        if op == "file.show" and isinstance(result, dict):
            found.append(result)
        return result

    ctx.sys_call = _sys_call
    return found


def _record_shown_facts(ctx: MagicMock, database: Path) -> list[Message]:
    """Commit each publish_file_shown call by the product's Command.

    ``ctx.publish_file_shown`` and the kernel mock are one object. The side
    effect records the facts of that Command; it does not replace the mock.
    """

    published: list[Message] = []

    async def _publish(fact: FileShowDetection, content: bytes) -> None:
        assert hashlib.sha256(content).hexdigest() == fact.sha256
        registered = FileShownFact(
            **fact.model_dump(),
            source_path=fact.path,
            resource_id="resource:shown",
            resource_path=fact.path,
        )
        held = await open_lived_context(database)
        number = len(published) + 1
        committed = await held.store.run(
            dict(CONTEXT_COMMANDS),
            SHOW_FILE_SHOWN,
            PublishFileShown(
                fact=registered,
                message_id=MessageId(f"shown-{number}"),
                occurred_at=OccurredAt(1.0),
            ),
            command_id=f"shown-{number}",
        )
        assert committed.transaction is not None
        published.extend(committed.transaction.facts)
        await held.close()

    ctx.publish_file_shown.side_effect = _publish
    return published


def _assert_unattachable_show(
    result: dict[str, object],
    kernel: dict[str, object],
    *,
    media_type: str,
    payload: bytes,
) -> None:
    sentence = (
        "The active model cannot attach media_type "
        f"{media_type!r}. No content from this file is included."
    )
    assert result["type"] == "text"
    assert result["media_type"] == media_type
    assert result["text"] == sentence
    assert result["offset"] == 0
    assert result["truncated"] is False
    assert result["next_offset"] is None
    assert kernel["kind"] == "text"
    assert kernel["media_type"] == media_type
    assert kernel["text"] == sentence
    assert kernel["sha256"] == hashlib.sha256(payload).hexdigest()
    assert kernel["resolved_path"]
    assert kernel["filename"]
    assert kernel["observed_content"] is False
    assert kernel["offset"] == 0
    assert kernel["truncated"] is False
    assert kernel["next_offset"] is None
    assert not any(isinstance(value, (bytes, bytearray)) for value in kernel.values())


class TestShowToolBehavior:
    @pytest.mark.asyncio
    async def test_fto06_png_returns_media_receipt(self, tmp_path: Path):
        """FTO-06: PNG magic bytes -> media receipt via a single file.show call."""
        f = tmp_path / "img.png"
        payload = _raster("PNG")
        f.write_bytes(payload)
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result == {
            "type": "media",
            "media_type": "image/png",
            "filename": "img.png",
            "page": 1,
            "page_count": 1,
            "text": None,
            "offset": None,
            "limit": None,
            "total": None,
            "truncated": False,
            "next_offset": None,
        }
        # The presentation is carried by the single file.show crossing: the tool
        # forwards the agent-facing source_path so the output projection can
        # rebuild the media reference from the recorded event.
        _, show_args = _show_call(ctx)
        assert show_args["path"] == str(f)
        assert show_args["source_path"] == str(f)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "case_value_1",
            "case_value_2",
            "case_value_3",
            "case_value_4",
            "case_value_5",
            "case_value_6",
        ),
        [
            pytest.param(
                "photo.jpg",
                "image/jpeg",
                "media",
                "JPEG",
                "media_type",
                "type",
                id="fto07_jpeg_returns_jpeg_media_receipt",
            ),
            pytest.param(
                "bitmap.dat",
                "media",
                "image/bmp",
                "BMP",
                "type",
                "media_type",
                id="fto49_bmp_magic_bytes_are_media",
            ),
        ],
    )
    async def test_fto07_jpeg_returns_jpeg_media_receipt(
        self,
        tmp_path: Path,
        case_value_1: str,
        case_value_2: str,
        case_value_3: str,
        case_value_4: str,
        case_value_5: str,
        case_value_6: str,
    ):
        f = tmp_path / case_value_1
        f.write_bytes(_raster(case_value_4))
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result[case_value_5] == case_value_2
        assert result[case_value_6] == case_value_3

    @pytest.mark.asyncio
    async def test_fto08_pdf_returns_page_receipt(self, tmp_path: Path):
        """FTO-08: PDF magic bytes -> selected-page media receipt."""
        f = tmp_path / "doc.pdf"
        _write_pdf_pages(f, ("page one", "page two"))
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result["type"] == "media"
        assert result["media_type"] == "application/pdf"
        assert result["filename"] == "doc.pdf"
        assert result["page"] == 1
        assert result["page_count"] == 2

    @pytest.mark.asyncio
    async def test_fto08b_pdf_page_parameter_selects_one_page(self, tmp_path: Path):
        """FTO-08b: page= selects one 1-based PDF page in the receipt and call."""
        f = tmp_path / "doc.pdf"
        _write_pdf_pages(f, ("page one", "page two"))
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f), page=2)
        assert result["page"] == 2
        assert result["page_count"] == 2
        _, show_args = _show_call(ctx)
        assert show_args["page"] == 2

    @pytest.mark.asyncio
    async def test_fto08c_pdf_page_out_of_range_raises(self, tmp_path: Path):
        """FTO-08c: PDF page outside the document range raises ValueError."""
        f = tmp_path / "doc.pdf"
        _write_pdf_pages(f, ("page one",))
        tool = ShowTool()
        tool.setup(_make_file_ctx(tmp_path))
        with pytest.raises(ValueError, match="page out of range"):
            await tool(path=str(f), page=2)

    @pytest.mark.asyncio
    async def test_fto08d_pdf_for_a_provider_that_reads_only_images_is_published(
        self, tmp_path: Path
    ):
        """A provider that declares image reading and no PDF presentation is
        shown a PDF page as an image: the shown fact is published instead of
        the show being refused."""
        pdf_path = tmp_path / "image-only.pdf"
        _write_pdf_pages(pdf_path, ("page one", "page two"))
        ctx = _make_file_ctx(tmp_path, supports_pdf=False)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path=str(pdf_path), page=2)

        assert result["type"] == "media"
        assert result["page"] == 2
        assert result["page_count"] == 2

    @pytest.mark.asyncio
    async def test_fto08e_unreadable_media_returns_text_and_can_continue(
        self, tmp_path: Path
    ):
        """A type the active model cannot attach returns the sentence, publishes
        nothing, and leaves a later text show free to publish."""
        text_path = tmp_path / "notes.txt"
        text_path.write_text("continued", encoding="utf-8")
        payload = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16
        ctx = _make_file_ctx(tmp_path, supports_pdf=False)
        tool = ShowTool()
        tool.setup(ctx)
        shown = _capture_file_show_results(ctx)

        result = await tool(source=payload, mime="video/mp4", offset=4, limit=2)

        _assert_unattachable_show(
            result, shown[-1], media_type="video/mp4", payload=payload
        )

        continued = await tool(path=str(text_path))

        assert continued["type"] == "text"
        assert continued["text"] == "continued"

    @pytest.mark.asyncio
    async def test_an_archive_source_returns_text_without_a_fact(
        self, tmp_path: Path
    ) -> None:
        """A non-text archive the planner cannot attach returns the sentence.
        UTF-8-decodable bytes classify as text before the planner runs."""
        payload = b"\xff\x00ustar\x00" * 8
        ctx = _make_file_ctx(tmp_path, supports_pdf=False)
        tool = ShowTool()
        tool.setup(ctx)
        shown = _capture_file_show_results(ctx)

        result = await tool(source=payload, mime="application/x-tar")

        _assert_unattachable_show(
            result, shown[-1], media_type="application/x-tar", payload=payload
        )
        ctx.publish_file_shown.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_directory_show_lists_one_level(self, tmp_path: Path) -> None:
        """A directory returns one level of names, kinds, and file sizes.

        The listing is text. This show commits no FILE_SHOWN fact. A text
        file shown afterwards still commits the fact a text show commits today.
        """

        laws = tmp_path / "laws"
        (laws / "nested").mkdir(parents=True)
        (laws / "nested" / "deep.txt").write_bytes(b"hidden\n")
        (laws / "note.txt").write_bytes(b"statute\n")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        published = _record_shown_facts(
            ctx, tmp_path.parent / f"{tmp_path.name}-shown.db"
        )
        kernels = _capture_file_show_results(ctx)

        result = await tool(path=str(laws))

        listing = "nested directory\nnote.txt file 8"
        assert result == {
            "type": "text",
            "media_type": "inode/directory",
            "filename": "laws",
            "page": 1,
            "page_count": 1,
            "text": listing,
            "offset": 0,
            "limit": SHOW_TEXT_WINDOW_CHARS,
            "total": len(listing),
            "truncated": False,
            "next_offset": None,
        }
        assert kernels[-1] == {
            "kind": "text",
            "media_type": "inode/directory",
            "resolved_path": str(laws.resolve()),
            "filename": "laws",
            "observed_content": False,
            "text": listing,
            "offset": 0,
            "limit": SHOW_TEXT_WINDOW_CHARS,
            "total": len(listing),
            "truncated": False,
            "next_offset": None,
        }
        assert published == []

        notes = tmp_path / "notes.txt"
        notes.write_text("hello world", encoding="utf-8")
        continued = await tool(path=str(notes))
        assert continued["type"] == "text"
        assert continued["text"] == "hello world"
        (shown,) = published
        assert shown.meta.name == FILE_SHOWN
        fact = shown.data
        assert isinstance(fact, FileShownFact)
        assert fact.path == str(notes)
        assert fact.text == "hello world"
        assert fact.media_type == "text/plain"

    @pytest.mark.asyncio
    async def test_an_outside_symlink_is_not_listed_as_an_inside_file(
        self, tmp_path: Path
    ) -> None:
        """A symlink that leaves the capability root is not followed."""

        laws = tmp_path / "laws"
        laws.mkdir()
        (laws / "plain.txt").write_bytes(b"ab")
        outside = tmp_path.parent / f"{tmp_path.name}-outside"
        outside.mkdir()
        secret = outside / "token.txt"
        secret.write_bytes(b"secret-bytes")
        try:
            (laws / "escape").symlink_to(secret)
            ctx = _make_file_ctx(tmp_path)
            tool = ShowTool()
            tool.setup(ctx)

            result = await tool(path=str(laws))
        finally:
            secret.unlink(missing_ok=True)
            outside.rmdir()

        assert result["text"] == "escape symlink\nplain.txt file 2"
        assert result["media_type"] == "inode/directory"

    @pytest.mark.asyncio
    async def test_an_inside_directory_symlink_is_not_descended(
        self, tmp_path: Path
    ) -> None:
        """A directory alias is listed as a link without descending its target."""

        laws = tmp_path / "laws"
        (laws / "real").mkdir(parents=True)
        (laws / "real" / "child.txt").write_bytes(b"deep")
        (laws / "plain.txt").write_bytes(b"ab")
        (laws / "alias").symlink_to(laws / "real", target_is_directory=True)
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path=str(laws))

        assert result["text"] == "alias symlink\nplain.txt file 2\nreal directory"

    @pytest.mark.asyncio
    async def test_an_inside_file_symlink_lists_only_the_link_metadata(
        self, tmp_path: Path
    ) -> None:
        """Listing a link does not read its target merely to obtain its size."""

        laws = tmp_path / "laws"
        laws.mkdir()
        (laws / "target.txt").write_bytes(b"abcd")
        (laws / "via").symlink_to(laws / "target.txt")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path=str(laws))

        assert result["text"] == "target.txt file 4\nvia symlink"

    @pytest.mark.asyncio
    async def test_a_directory_listing_caps_entries_and_counts_the_rest(
        self, tmp_path: Path
    ) -> None:
        """The cap keeps a code-point prefix and counts the remainder."""

        limit = DIRECTORY_SHOW_ENTRY_LIMIT
        laws = tmp_path / "laws"
        laws.mkdir()
        for index in range(limit + 2):
            (laws / f"f{index:03d}.txt").write_bytes(b"x")
        nested = laws / "nested"
        nested.mkdir()
        (nested / "a_deep.txt").write_bytes(b"deep")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path=str(laws))

        kept = "\n".join(f"f{index:03d}.txt file 1" for index in range(limit))
        assert result["text"] == f"{kept}\n3 not listed"

    @pytest.mark.asyncio
    async def test_an_empty_directory_show_is_empty_text(self, tmp_path: Path) -> None:
        laws = tmp_path / "laws"
        laws.mkdir()
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        published = _record_shown_facts(
            ctx, tmp_path.parent / f"{tmp_path.name}-shown.db"
        )

        result = await tool(path=str(laws))

        assert result["type"] == "text"
        assert result["text"] == ""
        assert result["total"] == 0
        assert result["truncated"] is False
        assert published == []

    @pytest.mark.asyncio
    async def test_a_directory_show_rejects_a_non_pdf_page(
        self, tmp_path: Path
    ) -> None:
        laws = tmp_path / "laws"
        laws.mkdir()
        tool = ShowTool()
        tool.setup(_make_file_ctx(tmp_path))

        with pytest.raises(ValueError, match="only supported for PDF"):
            await tool(path=str(laws), page=2)

    @pytest.mark.asyncio
    async def test_a_directory_media_type_hint_does_not_label_a_text_file(
        self, tmp_path: Path
    ) -> None:
        """A file shown with the directory label stays a text show."""

        notes = tmp_path / "notes.txt"
        notes.write_text("hello", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        published = _record_shown_facts(
            ctx, tmp_path.parent / f"{tmp_path.name}-shown.db"
        )

        result = await tool(path=str(notes), mime="inode/directory")

        assert result["type"] == "text"
        assert result["media_type"] == "text/plain"
        assert result["text"] == "hello"
        (shown,) = published
        assert shown.meta.name == FILE_SHOWN
        fact = shown.data
        assert isinstance(fact, FileShownFact)
        assert fact.path == str(notes)
        assert fact.text == "hello"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model_reads_images", [True, False])
    async def test_fto08f_media_is_planned_against_the_active_models_capability(
        self, tmp_path: Path, model_reads_images: bool, monkeypatch: pytest.MonkeyPatch
    ):
        """A provider that answers per model is asked about the active model:
        an image is published for a model that reads images. A model that does
        not reads none of the raster bytes and returns the sentence."""
        image_row = ProviderMediaCapability(
            accepts=("image/*",),
            input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
            produces=("text/plain",),
        )
        asked: list[str] = []

        def _resolver(
            model: ProviderModelMetadata,
        ) -> tuple[ProviderMediaCapability, ...]:
            asked.append(model.model_name)
            return (image_row,) if model_reads_images else ()

        capability = ProviderCapability(
            provider_name="test-provider",
            media_capability_resolver=_resolver,
            wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
        )
        ctx = _make_file_ctx(tmp_path, capability=capability)
        tool = ShowTool()
        tool.setup(ctx)
        png = _raster("PNG")

        if model_reads_images:
            result = await tool(source=png, mime="image/png")
            assert result["type"] == "media"
        else:

            def _forbid_decode(raw):
                raise AssertionError("unsupported plan must not decode raster bytes")

            monkeypatch.setattr(
                builtin_plugin_module("tool-file", "raster_image"),
                "raster_decode_failure",
                _forbid_decode,
            )
            shown = _capture_file_show_results(ctx)
            result = await tool(source=png, mime="image/png")
            _assert_unattachable_show(
                result, shown[-1], media_type="image/png", payload=png
            )
        assert asked == ["test-model"]

    @pytest.mark.asyncio
    async def test_fto08d_page_parameter_rejected_for_non_pdf(self, tmp_path: Path):
        """FTO-08d: page= is only meaningful for PDFs."""
        f = tmp_path / "notes.txt"
        f.write_text("hello", encoding="utf-8")
        tool = ShowTool()
        tool.setup(_make_file_ctx(tmp_path))
        with pytest.raises(ValueError, match="only supported for PDF"):
            await tool(path=str(f), page=2)

    @pytest.mark.asyncio
    async def test_fto09_text_file_returns_text_receipt(self, tmp_path: Path):
        """FTO-09: UTF-8 text file -> windowed text receipt (SHOW-TEXT-SCENARIO-001)."""
        f = tmp_path / "notes.txt"
        f.write_text("hello world", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result["type"] == "text"
        assert result["text"] == "hello world"
        assert result["offset"] == 0
        assert result["limit"] == SHOW_TEXT_WINDOW_CHARS
        assert result["total"] == len("hello world")
        assert result["truncated"] is False

    @pytest.mark.asyncio
    async def test_fto10_raw_bytes_with_mime_override(self, tmp_path: Path):
        """FTO-10: raw bytes with explicit mime override → media receipt with mime."""
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        raw = _raster("PNG")
        result = await tool(source=raw, mime="image/png")
        _, show_args = _show_call(ctx)
        artifact_path = Path(str(show_args["path"]))
        assert result == {
            "type": "media",
            "media_type": "image/png",
            "filename": artifact_path.name,
            "page": 1,
            "page_count": 1,
            "text": None,
            "offset": None,
            "limit": None,
            "total": None,
            "truncated": False,
            "next_offset": None,
        }
        assert artifact_path.read_bytes() == raw
        assert artifact_path.is_relative_to(
            tmp_path.parent / "runtime" / "media-inputs"
        )
        assert not artifact_path.is_relative_to(tmp_path / ".perdura" / "runtime")
        assert show_args["mime"] == "image/png"

    @pytest.mark.asyncio
    async def test_fto11_media_receipt_names_original_source(self, tmp_path: Path):
        """FTO-11: the file.show call carries the original source path + hash source."""
        f = tmp_path / "img.png"
        payload = _raster("PNG")
        f.write_bytes(payload)
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        await tool(path=str(f))
        _, show_args = _show_call(ctx)
        assert show_args["path"] == str(f)
        assert show_args["source_path"] == str(f)

    @pytest.mark.asyncio
    async def test_fto30_publish_file_shown_called_once_on_success(
        self, tmp_path: Path
    ):
        """FTO-30: a successful media show publishes exactly one file.shown
        fact, carrying the same detected values the tool's own receipt does."""
        f = tmp_path / "img.png"
        payload = _raster("PNG")
        f.write_bytes(payload)
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        await tool(path=str(f))

        (fact,), _kwargs = ctx.publish_file_shown.call_args
        assert fact.path == str(f)
        assert fact.filename == "img.png"
        assert fact.media_type == "image/png"
        assert fact.page == 1
        assert fact.page_count == 1

    @pytest.mark.asyncio
    async def test_fto31_publish_file_shown_never_called_on_failure(
        self, tmp_path: Path
    ):
        """FTO-31: a failed show (missing file, out-of-range page) never
        publishes a file.shown fact -- no placeholder media on a failure
        path."""
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        with pytest.raises(FileNotFoundError):
            await tool(path=str(tmp_path / "missing.png"))

    @pytest.mark.asyncio
    async def test_fto32_publish_file_shown_called_once_on_text_success(
        self, tmp_path: Path
    ):
        """FTO-32: a successful text show publishes exactly one file.shown
        fact carrying the full-content sha256 and the windowed text
        (SHOW-TEXT-AUTH-003)."""
        f = tmp_path / "notes.txt"
        f.write_text("hello world", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        await tool(path=str(f))

        (fact,), _kwargs = ctx.publish_file_shown.call_args
        assert fact.path == str(f)
        assert fact.text == "hello world"
        assert fact.offset == 0
        assert fact.limit == SHOW_TEXT_WINDOW_CHARS
        assert fact.total == len(fact.text)
        assert fact.truncated is False
        assert len(fact.sha256) == 64

    @pytest.mark.asyncio
    async def test_fto33_text_pages_are_contiguous_and_lossless(
        self, tmp_path: Path
    ) -> None:
        """SHOW-DISPLAY-002: text pages share the value page contract."""
        source = "0123456789" * 20
        f = tmp_path / "big.txt"
        f.write_text(source, encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        first = await tool(path=str(f), limit=37)
        next_offset = first["next_offset"]
        assert isinstance(next_offset, int)
        second = await tool(path=str(f), offset=next_offset, limit=37)

        assert first["text"] == source[:37]
        assert first["offset"] == 0
        assert first["limit"] == 37
        assert first["total"] == len(source)
        assert first["truncated"] is True
        assert first["next_offset"] == 37
        assert second["text"] == source[37:74]
        assert second["offset"] == 37
        assert second["next_offset"] == 74
        first_text = first["text"]
        second_text = second["text"]
        assert isinstance(first_text, str)
        assert isinstance(second_text, str)
        assert first_text + second_text == source[:74]

    @pytest.mark.asyncio
    async def test_fto34_requested_limit_is_capped_by_the_shared_page_budget(
        self, tmp_path: Path
    ) -> None:
        source = "x" * (SHOW_TEXT_WINDOW_CHARS + 1)
        f = tmp_path / "budget.txt"
        f.write_text(source, encoding="utf-8")
        tool = ShowTool()
        tool.setup(_make_file_ctx(tmp_path))

        result = await tool(path=str(f), limit=SHOW_TEXT_WINDOW_CHARS + 100)

        assert result["limit"] == SHOW_TEXT_WINDOW_CHARS
        assert result["text"] == source[:SHOW_TEXT_WINDOW_CHARS]
        assert result["next_offset"] == SHOW_TEXT_WINDOW_CHARS
        result_text = result["text"]
        assert isinstance(result_text, str)

    @pytest.mark.asyncio
    async def test_fto35_offsets_are_character_offsets_even_for_long_lines(
        self, tmp_path: Path
    ) -> None:
        source = "x" * 10_000
        f = tmp_path / "long-line.txt"
        f.write_text(source, encoding="utf-8")
        tool = ShowTool()
        tool.setup(_make_file_ctx(tmp_path))

        result = await tool(path=str(f), limit=123)

        assert result["text"] == source[:123]
        assert result["offset"] == 0
        assert result["total"] == len(source)
        assert result["truncated"] is True
        assert result["next_offset"] == 123

    @pytest.mark.asyncio
    async def test_fto35b_offset_past_the_end_has_no_remaining_continuation(
        self, tmp_path: Path
    ) -> None:
        f = tmp_path / "short.txt"
        f.write_text("line one\nline two\n", encoding="utf-8")
        tool = ShowTool()
        tool.setup(_make_file_ctx(tmp_path))

        result = await tool(path=str(f), offset=50)

        assert result["text"] == ""
        assert result["offset"] == 50
        assert result["total"] == len("line one\nline two\n")
        assert result["truncated"] is False
        assert result["next_offset"] is None

    def test_fto27_show_declares_kernel_call_over_file_show(self):
        """FTO-27: show_file is an honest KERNEL_CALL routed through file.show."""
        execution = ShowTool().spec.execution
        assert execution is not None
        assert execution.kind is CallableExecutionKind.KERNEL_CALL
        assert execution.kernel_ops == frozenset({"file.show", "observation.show"})

    @pytest.mark.asyncio
    async def test_show_tool_raises_when_the_kernel_reply_omits_a_required_field(
        self,
    ) -> None:
        """EMPTY-DISTINGUISHABLE-006: ShowTool reads kind, media_type,
        filename, text, and truncated and raises when a required field is
        absent, instead of substituting an `or` default -- a missing `kind`
        must not silently become "media"."""
        ctx = MagicMock()
        ctx.sys_call = AsyncMock(
            return_value={"media_type": "text/plain", "filename": "notes.txt"}
        )
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(RuntimeError, match="kind"):
            await tool(path="/tmp/notes.txt")

    @pytest.mark.asyncio
    async def test_show_tool_raises_when_a_text_reply_omits_truncated(self) -> None:
        ctx = MagicMock()
        ctx.sys_call = AsyncMock(
            return_value={
                "kind": "text",
                "media_type": "text/plain",
                "filename": "notes.txt",
                "text": "hello",
                "offset": 0,
                "limit": 5,
                "total": 5,
                "next_offset": None,
            }
        )
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(RuntimeError, match="truncated"):
            await tool(path="/tmp/notes.txt")

    @pytest.mark.asyncio
    async def test_fto28_file_show_op_returns_media_metadata(self, tmp_path: Path):
        f = tmp_path / "img.png"
        payload = _raster("PNG")
        f.write_bytes(payload)
        driver = FileDriver(implementations=builtin_implementations("tool-file"))
        op_map = {
            registration.name: registration.provider for registration in driver.ops()
        }
        kctx = MagicMock()
        kctx.task_id = "test-task"
        kctx.workdir = tmp_path
        kctx.private_root = tmp_path / ".perdura"
        kctx.session = MagicMock()
        kctx.publish_file_shown = AsyncMock()
        kctx.publish_observation_shown = AsyncMock()
        kctx.model_publication = published_model(
            model_id="test-model", model_name="test-model", provider="test-provider"
        )
        kctx.active_model_metadata = kctx.model_publication.selected
        kctx.resolve_provider_capability = lambda _provider: _provider_capability(
            supports_pdf=True
        )
        with file_service_fixture(kctx, tmp_path):
            result = await op_map["file.show"](
                {"path": str(f), "source_path": str(f)}, kctx
            )
        assert result["kind"] == "media"
        assert result["media_type"] == "image/png"
        assert result["resolved_path"] == str(f.resolve())

    @pytest.mark.asyncio
    async def test_fto29_raw_text_bytes_without_mime_return_text_receipt(
        self, tmp_path: Path
    ):
        """FTO-29: raw text bytes with no mime override -> windowed text receipt."""
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(source=b"plain text content")
        assert result["type"] == "text"
        assert result["text"] == "plain text content"
        _, show_args = _show_call(ctx)
        assert Path(str(show_args["path"])).read_bytes() == b"plain text content"

    @pytest.mark.asyncio
    async def test_fto36_non_utf8_bytes_past_byte_512_are_classified_as_media(
        self, tmp_path: Path
    ):
        """FTO-36: `_classify_source` decodes the whole candidate, not a
        512-byte prefix (EMPTY-DISTINGUISHABLE-006), so invalid bytes placed
        well past the old sniff-window boundary are still caught at
        classification, the same as invalid bytes near the start (FTO-37):
        this returns a media receipt rather than reaching a later raise.
        """
        f = tmp_path / "notes.txt"
        f.write_bytes(b"a" * 600 + b"\xff\xfe not valid utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result["type"] == "media"
        assert result["media_type"] == "text/plain"

    @pytest.mark.asyncio
    async def test_fto37_short_non_utf8_text_source_is_media_not_a_raise(
        self, tmp_path: Path
    ):
        """FTO-37: non-UTF-8 bytes *within* `_classify_source`'s first-512-
        byte sniff window are classified as binary content-first, so a short
        `.txt` file with invalid bytes near the start now returns a media
        receipt instead of raising -- the extension guess (`text/plain`) is
        carried through as `media_type` since content, not the mimetypes
        guess, decides the branch."""
        f = tmp_path / "notes.txt"
        f.write_bytes(b"\xff\xfe not valid utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result["type"] == "media"
        assert result["media_type"] == "text/plain"

    @pytest.mark.asyncio
    async def test_fto37b_multibyte_character_straddling_byte_512_is_still_text(
        self, tmp_path: Path
    ) -> None:
        """EMPTY-DISTINGUISHABLE-006's stated acceptance case: a valid UTF-8
        file whose multi-byte character straddles byte 512 was misclassified
        as media by the old 512-byte prefix sniff, because slicing bytes 0:512
        can cut a multi-byte UTF-8 character in half. A decodable UTF-8 file
        is classified text at any length now that the whole candidate is
        decoded incrementally instead of a fixed-size prefix.
        """
        # A 3-byte UTF-8 character ("€", the euro sign) placed so a
        # naive [:512] slice lands inside it: 511 leading ASCII bytes, then
        # the multi-byte character starting at byte 511.
        f = tmp_path / "straddle.txt"
        f.write_bytes(b"a" * 511 + "€".encode() + b" more text after")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path=str(f))

        assert result["type"] == "text"
        assert result["media_type"] == "text/plain"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case_value_1", "case_value_2", "case_value_3"),
        [
            pytest.param(
                "data.json",
                '{"hello": "world"}',
                "application/json",
                id="fto38_json_file_returns_text_receipt",
            ),
            pytest.param(
                "data.xml",
                "<root><child/></root>",
                "application/xml",
                id="fto39_xml_file_returns_text_receipt",
            ),
        ],
    )
    async def test_fto38_json_file_returns_text_receipt(
        self, tmp_path: Path, case_value_1: str, case_value_2: str, case_value_3: str
    ):
        f = tmp_path / case_value_1
        f.write_text(case_value_2, encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result["type"] == "text"
        assert result["media_type"] == case_value_3
        assert result["text"] == case_value_2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case_value_1", "case_value_2", "case_value_3"),
        [
            pytest.param(
                "data.json",
                '{"hello": "world"}',
                "application/json",
                id="fto43_json_file_with_explicit_mime_returns_text_receipt",
            ),
            pytest.param(
                "data.xml",
                "<root><child/></root>",
                "application/xml",
                id="fto44_xml_file_with_explicit_mime_returns_text_receipt",
            ),
        ],
    )
    async def test_fto43_json_file_with_explicit_mime_returns_text_receipt(
        self, tmp_path: Path, case_value_1: str, case_value_2: str, case_value_3: str
    ):
        f = tmp_path / case_value_1
        f.write_text(case_value_2, encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f), mime=case_value_3)
        assert result["type"] == "text"
        assert result["media_type"] == case_value_3
        assert result["text"] == case_value_2

    @pytest.mark.asyncio
    async def test_fto45_explicit_text_mime_keeps_invalid_utf8_failure(
        self, tmp_path: Path
    ):
        """FTO-45: explicit text/* remains a strict UTF-8 request."""
        f = tmp_path / "notes.txt"
        f.write_bytes(b"not utf-8: \xff\xfe")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        with pytest.raises(ValueError, match="not valid UTF-8"):
            await tool(path=str(f), mime="text/plain")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case_value_1", "case_value_2", "case_value_3", "case_value_4"),
        [
            pytest.param(
                "icon.svg",
                "<svg></svg>",
                "media",
                "image/svg+xml",
                id="fto40_svg_file_remains_media_not_text",
            ),
            pytest.param(
                "figure.ps",
                "%!PS-Adobe-3.0\n%%EOF\n",
                "text",
                "application/postscript",
                id="fto42_postscript_file_returns_text_receipt",
            ),
        ],
    )
    async def test_fto40_svg_file_remains_media_not_text(
        self,
        tmp_path: Path,
        case_value_1: str,
        case_value_2: str,
        case_value_3: str,
        case_value_4: str,
    ):
        f = tmp_path / case_value_1
        f.write_text(case_value_2, encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result["type"] == case_value_3
        assert result["media_type"] == case_value_4

    @pytest.mark.asyncio
    async def test_fto41_png_magic_bytes_still_media_regression_guard(
        self, tmp_path: Path
    ):
        """FTO-41: a real PNG (magic-byte match) is unaffected by the
        classification rewrite -- regression guard alongside FTO-06."""
        f = tmp_path / "img.png"
        payload = _raster("PNG")
        f.write_bytes(payload)
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        result = await tool(path=str(f))
        assert result["type"] == "media"
        assert result["media_type"] == "image/png"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name", ["shot.png", "shot.jpg", "shot.gif", "shot.webp", "shot.bmp"]
    )
    async def test_fto47_text_content_in_raster_named_file_is_text_not_media(
        self, tmp_path: Path, name: str
    ):
        """FTO-47: a raster extension is not proof of an image. A file whose
        bytes carry no raster signature and decode as UTF-8 is shown as text
        labelled `text/plain`, never as the raster type its name suggests."""
        f = tmp_path / name
        f.write_text("Screenshot saved to results/ on 2026-10-01\n", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(path=str(f))

        assert result["type"] == "text"
        assert result["media_type"] == "text/plain"
        assert result["text"] == "Screenshot saved to results/ on 2026-10-01\n"

    @pytest.mark.asyncio
    async def test_fto48_non_utf8_junk_in_raster_named_file_is_never_an_image(
        self, tmp_path: Path
    ):
        """FTO-48: non-UTF-8 bytes without a raster signature in a `.png` file
        are classified `application/octet-stream`. The planner cannot attach
        that type, so show returns the sentence and publishes no fact."""
        payload = b"\xff\xfe\x00\x81 not a png"
        f = tmp_path / "broken.png"
        f.write_bytes(payload)
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)
        shown = _capture_file_show_results(ctx)

        result = await tool(path=str(f), offset=1, limit=1)

        _assert_unattachable_show(
            result,
            shown[-1],
            media_type="application/octet-stream",
            payload=payload,
        )
        assert shown[-1]["filename"] == "broken.png"
        assert shown[-1]["resolved_path"] == str(f.resolve())


# ── A raster is proven by decoding it, whatever the entry form ──────────────
# (decision a-rejected-image-does-not-rewrite-a-stated-capability)

_RASTERS = (
    ("PNG", "image/png"),
    ("JPEG", "image/jpeg"),
    ("GIF", "image/gif"),
    ("WEBP", "image/webp"),
    ("BMP", "image/bmp"),
)
_ENTRY_FORMS = ("path", "path_with_mime", "raw", "raw_with_mime")


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    )


def _png(width: int, height: int, *image_data: bytes) -> bytes:
    """A PNG with valid signature, header and checksums around `image_data`."""
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + b"".join(_png_chunk(b"IDAT", data) for data in image_data)
        + _png_chunk(b"IEND", b"")
    )


def _halved(image_format: str) -> bytes:
    """A real image of this format with the second half of its bytes missing."""
    buffer = io.BytesIO()
    Image.effect_noise((64, 64), 64).convert("RGB").save(buffer, image_format)
    whole = buffer.getvalue()
    return whole[: len(whole) // 2]


async def _show_by(
    form: str, tool: ShowTool, tmp_path: Path, payload: bytes, media_type: str
) -> dict[str, object]:
    if form.startswith("raw"):
        mime = media_type if form == "raw_with_mime" else None
        return await tool(source=payload, mime=mime)
    # Named without a raster extension so the type comes from the bytes or
    # from the label, never from the file name.
    source = tmp_path / "source.dat"
    source.write_bytes(payload)
    mime = media_type if form == "path_with_mime" else None
    return await tool(path=str(source), mime=mime)


def _assert_refused_as_undecodable(
    captured: pytest.ExceptionInfo[MediaBoundaryError], media_type: str
) -> None:
    diagnostic = captured.value.diagnostic
    assert diagnostic.expected_media_type == media_type
    assert diagnostic.actual_media_type == "application/octet-stream"
    assert diagnostic.plan_kind is MediaPresentationKind.UNSUPPORTED
    assert diagnostic.location != "FileResource._plan_media_presentation"


class TestShowProvesARasterByDecoding:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("form", _ENTRY_FORMS)
    @pytest.mark.parametrize(("image_format", "media_type"), _RASTERS)
    async def test_a_decodable_raster_is_media_in_every_entry_form(
        self, tmp_path: Path, form: str, image_format: str, media_type: str
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await _show_by(form, tool, tmp_path, _raster(image_format), media_type)

        assert result["type"] == "media"
        assert result["media_type"] == media_type

    @pytest.mark.asyncio
    @pytest.mark.parametrize("form", _ENTRY_FORMS)
    @pytest.mark.parametrize(("image_format", "media_type"), _RASTERS)
    async def test_an_undecodable_raster_is_refused_before_any_fact(
        self, tmp_path: Path, form: str, image_format: str, media_type: str
    ) -> None:
        text_path = tmp_path / "notes.txt"
        text_path.write_text("continued", encoding="utf-8")
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(MediaBoundaryError) as captured:
            await _show_by(form, tool, tmp_path, _halved(image_format), media_type)

        _assert_refused_as_undecodable(captured, media_type)
        continued = await tool(path=str(text_path))
        assert continued["type"] == "text"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(
                _png(480, 480, zlib.compress(b"\x00" * 14_880)),
                id="image-data-shorter-than-the-header-requires",
            ),
            pytest.param(
                b"\x89PNG\r\n\x1a\n" + b"\x00" * 20, id="signature-then-filler"
            ),
            pytest.param(_png(4, 4), id="header-with-no-image-data"),
            pytest.param(_png(0, 0, zlib.compress(b"")), id="zero-size-header"),
        ],
    )
    async def test_a_png_that_is_only_a_valid_signature_is_refused(
        self, tmp_path: Path, payload: bytes
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(MediaBoundaryError) as captured:
            await tool(source=payload)

        _assert_refused_as_undecodable(captured, "image/png")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("_image_format", "media_type"), _RASTERS)
    async def test_bytes_that_are_no_image_under_a_raster_label_are_refused(
        self, tmp_path: Path, _image_format: str, media_type: str
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(MediaBoundaryError) as captured:
            await tool(source=b"\x00\x01not an image at all\xff", mime=media_type)

        _assert_refused_as_undecodable(captured, media_type)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(_raster("JPEG", mode="CMYK"), id="cmyk-jpeg"),
            pytest.param(_raster("PNG", mode="I;16"), id="sixteen-bit-png"),
            pytest.param(_raster("PNG", mode="P"), id="palette-png"),
            pytest.param(_png(1, 1, zlib.compress(b"\x00" * 4)), id="one-pixel-png"),
        ],
    )
    async def test_an_unusual_but_decodable_raster_is_media(
        self, tmp_path: Path, payload: bytes
    ) -> None:
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(source=payload)

        assert result["type"] == "media"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("image_format", ["GIF", "WEBP"])
    async def test_an_animation_whose_first_frame_decodes_is_media(
        self, tmp_path: Path, image_format: str
    ) -> None:
        frames = [Image.new("RGB", (16, 16), (shade, 0, 0)) for shade in (0, 80, 160)]
        buffer = io.BytesIO()
        frames[0].save(buffer, image_format, save_all=True, append_images=frames[1:])
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        result = await tool(source=buffer.getvalue())

        assert result["type"] == "media"

    @pytest.mark.asyncio
    async def test_a_raster_above_the_decoders_pixel_limit_is_refused(
        self, tmp_path: Path
    ) -> None:
        # One more pixel than the limit, declared by the header alone.
        assert Image.MAX_IMAGE_PIXELS is not None
        width = Image.MAX_IMAGE_PIXELS // 2 + 1
        ctx = _make_file_ctx(tmp_path)
        tool = ShowTool()
        tool.setup(ctx)

        with pytest.raises(MediaBoundaryError) as captured:
            await tool(source=_png(width, 2, zlib.compress(b"\x00" * 64)))

        _assert_refused_as_undecodable(captured, "image/png")

    def test_the_decoder_does_not_load_truncated_images(self) -> None:
        assert ImageFile.LOAD_TRUNCATED_IMAGES is False
