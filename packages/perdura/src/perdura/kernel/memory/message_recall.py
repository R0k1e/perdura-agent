"""Automatic per-message memory recall.

For each mailbox message, one query is derived from its own visible content
and searched against every bound memory store -- the Job's own and the
instance's. Hits scoring at or above the policy's threshold are kept, ranked
together by score (every runtime scores on one scale), identified by store and
path, and capped at the policy's hit limit across both stores; the result is
attached to that exact message's `memory` field, never to any other message.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from perdura.abi.notice.message_transform import (
    AgentVisibleMessageMemoryHit,
)
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import (
    MemorySearchHit,
    memory_excerpt,
    memory_record_markers,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field


class MemoryRecallPolicy(BaseModel):
    """Selection numbers every memory runtime's recall obeys.

    Scores are compared on the `[0.0, 1.0]` relevance scale every
    `MemoryRuntime.search` implementation returns, so one threshold means the
    same thing whichever runtime is bound. The field defaults are the shipped
    policy; a Job whose corpus wants different selection overrides them through
    the configuration of the plugin contributing the memory surface.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    score_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    hit_limit: int = Field(default=3, ge=1)
    search_fanout: int = Field(default=10, ge=1)
    query_char_limit: int = Field(default=360, ge=1)


def _ranked_hits(
    hits: Sequence[tuple[ContextId, MemorySearchHit]],
    *,
    policy: MemoryRecallPolicy,
    now: datetime,
) -> tuple[AgentVisibleMessageMemoryHit, ...]:
    eligible = sorted(
        ((store, hit) for store, hit in hits if hit.score >= policy.score_threshold),
        key=lambda item: (-item[1].score, str(item[0]), item[1].record.path),
    )
    return tuple(
        AgentVisibleMessageMemoryHit(
            context_id=store,
            path=hit.record.path,
            title=hit.record.title,
            excerpt=memory_excerpt(hit.matched_lines),
            score=hit.score,
            tags=hit.record.tags,
            markers=memory_record_markers(hit.record, now=now),
        )
        for store, hit in eligible[: policy.hit_limit]
    )


async def _search_hits(
    query: str,
    *,
    runtimes: Mapping[ContextId, MemoryRuntime],
    policy: MemoryRecallPolicy,
    now: datetime,
) -> tuple[AgentVisibleMessageMemoryHit, ...]:
    compacted = " ".join(query.split())[: policy.query_char_limit]
    if not compacted:
        return ()
    hits = [
        (store, hit)
        for store, runtime in runtimes.items()
        for hit in await runtime.search(compacted, limit=policy.search_fanout)
    ]
    return _ranked_hits(hits, policy=policy, now=now)


async def recall_text_memory(
    text: str,
    *,
    runtimes: Mapping[ContextId, MemoryRuntime],
    policy: MemoryRecallPolicy,
    now: datetime,
) -> tuple[AgentVisibleMessageMemoryHit, ...]:
    """Search what one input says and return its bounded, ranked hits."""

    return await _search_hits(text, runtimes=runtimes, policy=policy, now=now)


__all__ = [
    "MemoryRecallPolicy",
    "recall_text_memory",
]
