"""Behavior tests for automatic per-message memory recall.

Covers the current design: recall runs per `AgentVisibleMessage`, and a hit
attaches only to the exact message whose own query produced it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.memory_records import (
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
    MemoryStatus,
)
from perdura.kernel.memory.message_recall import (
    MemoryRecallPolicy,
    recall_agent_visible_message_memory,
    recall_message_memory,
    recall_visible_messages_memory,
)
from perdura.primitive.identities import ContextId, MessageId, RuntimeComponentId

_OWNER = ContextId("recall-owner")
_SHARED = ContextId("recall-shared")
_POLICY = MemoryRecallPolicy()
_NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)


class _StaticMemoryRuntime:
    """Provider-edge test double returning one fixed hit set for every query."""

    def __init__(self, hits: tuple[MemorySearchHit, ...]) -> None:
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
    tags: tuple[str, ...] = (),
) -> MemoryRecord:
    return MemoryRecord(
        path=path,
        type="insight",
        title=f"title-{path}",
        content=content or f"content for {path}",
        tags=tags,
    )


def _message(message_id: str, text: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:recall"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": text},
    )


@pytest.mark.anyio
async def test_recall_attaches_hits_to_their_own_message_only() -> None:
    runtime = _StaticMemoryRuntime(
        (MemorySearchHit(record=_record("seed"), score=0.9),)
    )
    one = _message("inbox-1", "first message text")
    two = _message("inbox-2", "second message text")

    recalled = await recall_visible_messages_memory(
        (one, two), runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert len(recalled) == 2
    for message in recalled:
        assert tuple(hit.path for hit in message.memory) == ("seed",)
    assert tuple(message.meta.message_id for message in recalled) == (
        one.meta.message_id,
        two.meta.message_id,
    )
    # Each message queries independently on its own content.
    assert len(runtime.queries) == 2
    assert runtime.queries[0] != runtime.queries[1]


@pytest.mark.anyio
async def test_a_message_with_no_matching_hits_gets_no_other_messages_hits() -> None:
    seed = _record("seed")

    async def _search_only_for_second(
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        del filters, offset
        if "second" not in query:
            return []
        return [MemorySearchHit(record=seed, score=0.9)][:limit]

    class _SelectiveRuntime:
        search = staticmethod(_search_only_for_second)

    one = _message("inbox-1", "first message text")
    two = _message("inbox-2", "second message text")

    recalled = await recall_visible_messages_memory(
        (one, two),
        runtimes={_OWNER: _SelectiveRuntime()},
        policy=_POLICY,
        now=_NOW,
    )

    first, second = recalled
    assert first.meta.message_id == MessageId("inbox-1")
    assert first.memory == ()
    assert second.meta.message_id == MessageId("inbox-2")
    assert tuple(hit.path for hit in second.memory) == ("seed",)


@pytest.mark.anyio
async def test_hits_below_the_score_threshold_are_dropped() -> None:
    runtime = _StaticMemoryRuntime(
        (MemorySearchHit(record=_record("weak"), score=_POLICY.score_threshold - 0.01),)
    )
    message = _message("inbox-1", "text")

    hits = await recall_message_memory(
        message, runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert hits == ()


@pytest.mark.anyio
async def test_hits_at_or_above_the_score_threshold_are_kept() -> None:
    runtime = _StaticMemoryRuntime(
        (MemorySearchHit(record=_record("strong"), score=_POLICY.score_threshold),)
    )
    message = _message("inbox-1", "text")

    hits = await recall_message_memory(
        message, runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert tuple(hit.path for hit in hits) == ("strong",)


@pytest.mark.anyio
async def test_only_the_top_three_eligible_hits_survive_ranked_by_score() -> None:
    hits = tuple(
        MemorySearchHit(
            record=_record(f"r{index}"),
            score=_POLICY.score_threshold + index * 0.01,
        )
        for index in range(5)
    )
    runtime = _StaticMemoryRuntime(hits)
    message = _message("inbox-1", "text")

    recalled = await recall_message_memory(
        message, runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert len(recalled) == _POLICY.hit_limit
    assert [hit.score for hit in recalled] == sorted(
        (hit.score for hit in recalled), reverse=True
    )
    assert {hit.path for hit in recalled} == {"r4", "r3", "r2"}


@pytest.mark.anyio
async def test_a_hit_carries_the_concepts_own_path_title_excerpt_score_and_tags() -> (
    None
):
    concept = _record(
        "work/projects/perdura/okf-gaps",
        content="  Requiring six frontmatter   keys rejects conformant bundles.  ",
        tags=("okf", "memory"),
    )
    runtime = _StaticMemoryRuntime(
        (
            MemorySearchHit(
                record=concept,
                score=0.767,
                matched_lines=(
                    "Requiring six frontmatter   keys rejects conformant bundles.",
                ),
            ),
        )
    )
    message = _message("inbox-1", "okf memory format")

    hits = await recall_message_memory(
        message, runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert len(hits) == 1
    hit = hits[0]
    assert hit.path == "work/projects/perdura/okf-gaps"
    assert hit.title == "title-work/projects/perdura/okf-gaps"
    assert hit.excerpt == "Requiring six frontmatter   keys rejects conformant bundles."
    assert hit.score == 0.767
    assert hit.tags == ("okf", "memory")


@pytest.mark.anyio
async def test_an_untagged_concept_recalls_with_no_tags() -> None:
    runtime = _StaticMemoryRuntime(
        (MemorySearchHit(record=_record("notes/research/okf"), score=0.5),)
    )
    message = _message("inbox-1", "okf")

    hits = await recall_message_memory(
        message, runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert tuple(hit.tags for hit in hits) == ((),)


@pytest.mark.anyio
async def test_no_configured_runtime_leaves_messages_unchanged() -> None:
    one = _message("inbox-1", "first")

    recalled = await recall_visible_messages_memory(
        (one,), runtimes={}, policy=_POLICY, now=_NOW
    )

    assert recalled == (one,)


@pytest.mark.anyio
async def test_attaching_memory_to_one_message_preserves_its_data_and_guide() -> None:
    runtime = _StaticMemoryRuntime(
        (MemorySearchHit(record=_record("seed"), score=0.9),)
    )
    message = _message("inbox-1", "first").model_copy(update={"guide": ("read",)})

    recalled = await recall_agent_visible_message_memory(
        message, runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert recalled.data == message.data
    assert recalled.guide == message.guide
    assert recalled.meta == message.meta
    assert tuple(hit.path for hit in recalled.memory) == ("seed",)


class _ReadOnlyMemoryRuntime(_StaticMemoryRuntime):
    """A runtime whose every write path fails, so recall cannot use one."""

    async def upsert(self, record: MemoryRecord) -> str:
        raise AssertionError(f"recall wrote to memory: upsert path={record.path!r}")

    async def delete(self, path: str) -> bool:
        raise AssertionError(f"recall wrote to memory: delete path={path!r}")

    async def initialize(self) -> None:
        raise AssertionError("recall reinitialized memory")

    async def shutdown(self) -> None:
        raise AssertionError("recall shut down the memory runtime")


@pytest.mark.anyio
async def test_recall_reads_memory_without_mutating_it() -> None:
    """Context assembly may consult Memory; only the Tool surface may change it."""

    runtime = _ReadOnlyMemoryRuntime(
        (MemorySearchHit(record=_record("seed"), score=0.9),)
    )
    messages = (_message("inbox-1", "first"), _message("inbox-2", "second"))

    recalled = await recall_visible_messages_memory(
        messages, runtimes={_OWNER: runtime}, policy=_POLICY, now=_NOW
    )

    assert tuple(hit.path for hit in recalled[0].memory) == ("seed",)
    assert tuple(hit.path for hit in recalled[1].memory) == ("seed",)
    assert len(runtime.queries) == 2


def _marked(path: str, **fields: object) -> MemoryRecord:
    return _record(path).model_copy(update=fields)


@pytest.mark.anyio
async def test_a_hit_carries_the_markers_its_concept_carries() -> None:
    concept = _marked(
        "notes/old-window",
        status=MemoryStatus.DEPRECATED,
        stale_after=datetime(2026, 1, 1, tzinfo=UTC),
    )
    runtime = _StaticMemoryRuntime((MemorySearchHit(record=concept, score=0.9),))

    hits = await recall_message_memory(
        _message("inbox-1", "window"),
        runtimes={_OWNER: runtime},
        policy=_POLICY,
        now=_NOW,
    )

    assert [hit.markers for hit in hits] == [
        ("deprecated", "stale since 2026-01-01T00:00:00Z")
    ]


@pytest.mark.anyio
async def test_a_concept_without_status_recalls_with_no_marker() -> None:
    runtime = _StaticMemoryRuntime(
        (MemorySearchHit(record=_record("notes/plain"), score=0.9),)
    )

    hits = await recall_message_memory(
        _message("inbox-1", "plain"),
        runtimes={_OWNER: runtime},
        policy=_POLICY,
        now=_NOW,
    )

    assert [hit.markers for hit in hits] == [()]


@pytest.mark.anyio
async def test_staleness_is_judged_against_the_instant_the_caller_states() -> None:
    concept = _marked(
        "notes/window", stale_after=datetime(2026, 9, 21, 10, 30, tzinfo=UTC)
    )
    runtime = _StaticMemoryRuntime((MemorySearchHit(record=concept, score=0.9),))
    message = _message("inbox-1", "window")

    before = await recall_message_memory(
        message,
        runtimes={_OWNER: runtime},
        policy=_POLICY,
        now=datetime(2026, 9, 21, 10, 29, tzinfo=UTC),
    )
    after = await recall_message_memory(
        message,
        runtimes={_OWNER: runtime},
        policy=_POLICY,
        now=datetime(2026, 9, 21, 10, 30, tzinfo=UTC),
    )

    assert [hit.markers for hit in before] == [()]
    assert [hit.markers for hit in after] == [("stale since 2026-09-21T10:30:00Z",)]


@pytest.mark.anyio
async def test_status_neither_drops_nor_reorders_a_recalled_concept() -> None:
    plain = _record("notes/plain")
    deprecated = _marked("notes/deprecated", status=MemoryStatus.DEPRECATED)
    stale = _marked("notes/stale", stale_after=datetime(2020, 1, 1, tzinfo=UTC))
    runtime = _StaticMemoryRuntime(
        (
            MemorySearchHit(record=plain, score=0.6),
            MemorySearchHit(record=deprecated, score=0.9),
            MemorySearchHit(record=stale, score=0.8),
        )
    )

    hits = await recall_message_memory(
        _message("inbox-1", "notes"),
        runtimes={_OWNER: runtime},
        policy=_POLICY,
        now=_NOW,
    )

    assert [hit.path for hit in hits] == [
        "notes/deprecated",
        "notes/stale",
        "notes/plain",
    ]


@pytest.mark.anyio
async def test_hits_from_two_contexts_rank_together_within_one_total_limit() -> None:
    """One policy, one scale and one limit preserve each exact Context owner."""

    owned = _StaticMemoryRuntime(
        (
            MemorySearchHit(record=_record("shared/name"), score=0.9),
            MemorySearchHit(record=_record("notes/draft"), score=0.6),
        )
    )
    shared = _StaticMemoryRuntime(
        (
            MemorySearchHit(record=_record("shared/name"), score=0.8),
            MemorySearchHit(record=_record("preferences/format"), score=0.7),
        )
    )

    hits = await recall_message_memory(
        _message("m1", "report format"),
        runtimes={_OWNER: owned, _SHARED: shared},
        policy=_POLICY,
        now=_NOW,
    )

    assert [(hit.context_id, hit.path) for hit in hits] == [
        (_OWNER, "shared/name"),
        (_SHARED, "shared/name"),
        (_SHARED, "preferences/format"),
    ]
    assert len(hits) == _POLICY.hit_limit
