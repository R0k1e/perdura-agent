"""The Host answers others between the blocks of a file it writes."""

import io
from contextlib import ExitStack, nullcontext
from unittest.mock import Mock

import anyio
import pytest
from anyio.lowlevel import checkpoint
from perdura.plugins.tool.download_files import DownloadStage


@pytest.mark.anyio
async def test_others_have_their_turn_while_a_file_is_written() -> None:
    content = bytes(range(256)) * 4096 * 3 + b"end"
    stream = io.BytesIO()
    stage = DownloadStage(
        directory=Mock(),
        filename="large.bin",
        target=Mock(),
        stream=stream,
        resources=ExitStack(),
        authority=Mock(
            write_revision=Mock(return_value="granted"),
            admit_filesystem_route=Mock(return_value=nullcontext()),
        ),
    )
    seen: set[int] = set()

    async def other() -> None:
        while len(stream.getvalue()) < len(content):
            seen.add(len(stream.getvalue()))
            await checkpoint()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(other)
        await stage.write(content)

    assert stream.getvalue() == content
    assert len(seen - {0}) >= 2
