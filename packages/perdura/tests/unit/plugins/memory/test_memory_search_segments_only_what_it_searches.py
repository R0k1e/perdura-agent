"""Memory search resolves its segmenter only for a store that holds something.

The segmenter is resolved through the Host's implementation resolver, so the
resolutions this store asks for, and the thread each one runs on, are read at
that port.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.plugin.implementation import PluginImplementationReference
from perdura.abi.plugin.memory_records import MemoryRecord


class _RecordingImplementations:
    def __init__(self) -> None:
        self._inner = builtin_implementations("llm-wiki")
        self.resolutions: list[tuple[str, int]] = []

    def resolve[Implementation](
        self, reference: PluginImplementationReference[Implementation]
    ) -> Implementation:
        self.resolutions.append((reference.module, threading.get_ident()))
        return self._inner.resolve(reference)


@pytest.mark.anyio
async def test_an_empty_store_answers_without_its_segmenter_and_a_written_one_segments_off_the_loop(
    tmp_path: Path,
) -> None:
    implementations = _RecordingImplementations()
    store = AuthorizedMemoryStore(tmp_path / "memory", implementations=implementations)
    (tmp_path / "memory").mkdir()
    await store.initialize()
    loop_thread = threading.get_ident()

    assert await store.search("记忆检索") == []
    assert implementations.resolutions == []

    await store.upsert(
        MemoryRecord(
            path="notes/retrieval.md",
            type="insight",
            title="记忆检索",
            description="Use when 记忆检索 matters",
            content="记忆检索的笔记。",
            tags=(),
        )
    )
    hits = await store.search("记忆检索")

    assert [hit.record.path for hit in hits] == ["notes/retrieval.md"]
    assert len(implementations.resolutions) == 1
    assert all(thread != loop_thread for _module, thread in implementations.resolutions)
    await store.shutdown()
