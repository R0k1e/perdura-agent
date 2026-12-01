"""The shared media_ref boundary guard every non-extended Provider adapter uses.

Provider messages carry media as neutral content blocks, so a Provider adapter that has
not been extended to consume `media_ref` content blocks must fail through
`MediaBoundaryError`, not silently drop or flatten the block.
"""

from __future__ import annotations

import pytest
from perdura.abi.plugin.media import (
    MediaBoundaryError,
    MediaPresentationKind,
    reject_unhandled_media_ref_blocks,
)


def _media_ref_block() -> dict[str, object]:
    return {
        "type": "media_ref",
        "path": "/workdir/attachments/report.png",
        "filename": "report.png",
        "media_type": "image/png",
        "sha256": "a" * 64,
        "source_path": "/workdir/attachments/report.png",
    }


def test_plain_text_content_passes_through() -> None:
    reject_unhandled_media_ref_blocks("plain text", location="test")


def test_text_only_block_list_passes_through() -> None:
    reject_unhandled_media_ref_blocks(
        [{"type": "text", "text": "hello"}], location="test"
    )


def test_already_supported_block_types_pass_through() -> None:
    reject_unhandled_media_ref_blocks(
        [{"type": "image_url", "image_url": {"url": "https://example/x.png"}}],
        location="test",
    )


def test_media_ref_block_raises_media_boundary_error() -> None:
    with pytest.raises(MediaBoundaryError) as excinfo:
        reject_unhandled_media_ref_blocks(
            [{"type": "text", "text": "hi"}, _media_ref_block()],
            location="ExampleAdapter._assemble",
        )

    diagnostic = excinfo.value.diagnostic
    assert diagnostic.location == "ExampleAdapter._assemble"
    assert diagnostic.path == "/workdir/attachments/report.png"
    assert diagnostic.expected_media_type == "image/png"
    assert diagnostic.plan_kind == MediaPresentationKind.UNSUPPORTED


def test_media_ref_block_raises_even_with_missing_optional_fields() -> None:
    with pytest.raises(MediaBoundaryError):
        reject_unhandled_media_ref_blocks([{"type": "media_ref"}], location="test")


def test_tuple_content_is_checked_the_same_as_list_content() -> None:
    with pytest.raises(MediaBoundaryError):
        reject_unhandled_media_ref_blocks(
            ({"type": "text", "text": "hi"}, _media_ref_block()),
            location="test",
        )
