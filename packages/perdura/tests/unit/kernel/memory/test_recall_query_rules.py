"""Recall asks what one input says, once, bounded, and returns matched lines."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from perdura.abi.plugin.memory_records import (
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
    memory_excerpt,
)
from perdura.kernel.memory.message_recall import (
    MemoryRecallPolicy,
    recall_text_memory,
)
from perdura.primitive.identities import ContextId

_POLICY = MemoryRecallPolicy()
_NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)
_CONTEXT_ID = ContextId("context-recall")


class _RecordingRuntime:
    def __init__(self, hits: tuple[MemorySearchHit, ...] = ()) -> None:
        self._hits = hits
        self.queries: list[str] = []

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        del filters, offset
        self.queries.append(query)
        return list(self._hits[:limit])


def _record(
    path: str,
    *,
    content: str = "",
    title: str = "",
) -> MemoryRecord:
    return MemoryRecord(
        path=path,
        type="insight",
        title=title or f"title-{path}",
        content=content or f"content for {path}",
    )


def test_shipped_recall_score_threshold_is_one_half() -> None:
    assert MemoryRecallPolicy().score_threshold == 0.5


async def _recall(text: str, runtime: _RecordingRuntime):
    return await recall_text_memory(
        text, runtimes={_CONTEXT_ID: runtime}, policy=_POLICY, now=_NOW
    )


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["", "  \n\t "])
async def test_an_input_that_says_nothing_is_not_queried(text: str) -> None:
    runtime = _RecordingRuntime((MemorySearchHit(record=_record("seed"), score=1.0),))

    assert await _recall(text, runtime) == ()
    assert runtime.queries == []


@pytest.mark.anyio
async def test_a_long_input_issues_one_compacted_and_truncated_query() -> None:
    runtime = _RecordingRuntime((MemorySearchHit(record=_record("seed"), score=1.0),))
    text = (
        "Deploy the checklist before promoting a release.\n "
        "Confirm every gate. Repeat the same sentence for padding.\n "
    ) * 20
    assert len(text) > _POLICY.query_char_limit

    hits = await _recall(text, runtime)

    assert runtime.queries == [" ".join(text.split())[: _POLICY.query_char_limit]]
    assert tuple(hit.path for hit in hits) == ("seed",)


@pytest.mark.anyio
async def test_excerpt_is_the_matched_lines_and_empty_when_no_line_matched() -> None:
    matched_lines = ("the deploy checklist lives here", "run the deploy checklist")
    runtime = _RecordingRuntime(
        (
            MemorySearchHit(
                record=_record(
                    "ops/deploy", content="opening\n" + "\n".join(matched_lines)
                ),
                score=0.9,
                matched_lines=matched_lines,
            ),
            MemorySearchHit(
                record=_record("ops/titled", content="An opening no query matched."),
                score=0.8,
            ),
        )
    )
    hits = await _recall("deploy checklist", runtime)

    assert runtime.queries == ["deploy checklist"]
    assert [(hit.path, hit.excerpt) for hit in hits] == [
        ("ops/deploy", memory_excerpt(matched_lines)),
        ("ops/titled", ""),
    ]
