"""Property tests for the shared QR artifact renderer (DRY: weixin + feishu)."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.plugins.gateway.common.qr_artifact_render import (
    QR_ARTIFACT_FILENAME,
    write_qr_artifact,
)


@settings(max_examples=60)
@given(content=st.text(min_size=1, max_size=512))
def test_non_empty_content_writes_scannable_svg(content: str) -> None:
    with tempfile.TemporaryDirectory() as raw_dir:
        directory = Path(raw_dir) / "gateway" / "feishu" / "main"

        artifact = write_qr_artifact(content, directory=directory)

        path = Path(artifact)
        assert path.is_file()
        assert path.name == QR_ARTIFACT_FILENAME
        assert path.read_bytes().lstrip().startswith(b"<?xml")


def test_missing_parent_directory_is_created() -> None:
    with tempfile.TemporaryDirectory() as raw_dir:
        directory = Path(raw_dir) / "deep" / "nested" / "dir"

        artifact = write_qr_artifact(
            "https://accounts.feishu.cn/x", directory=directory
        )

        assert Path(artifact).is_file()


def test_empty_content_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as raw_dir:
        with pytest.raises(ValueError, match="non-empty QR payload"):
            write_qr_artifact("", directory=Path(raw_dir))
