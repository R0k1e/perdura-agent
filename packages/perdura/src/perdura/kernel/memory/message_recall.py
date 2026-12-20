"""Automatic per-message memory recall.

For each mailbox message, one query is derived from its own visible content
and searched against every bound memory store -- the Job's own and the
instance's. Hits scoring at or above the policy's threshold are kept, ranked
together by score (every runtime scores on one scale), identified by store and
path, and capped at the policy's hit limit across both stores; the result is
attached to that exact message's `memory` field, never to any other message.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime

import anyio
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    MailboxItemKind,
    mailbox_item_kind,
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


def _payload_prose(value: object) -> Iterator[str]:
    """Yield every string a payload carries, and none of the structure holding it.

    Field names, the Message name, and JSON punctuation are how the payload is
    shaped, not what it says. They match no concept in a corpus, and because a
    document's score is its matched terms over its total terms, every one of
    them that reaches the query dilutes the terms that can match.
    """

    if isinstance(value, str):
        yield value
        return
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _payload_prose(item)
        return
    if isinstance(value, Sequence):
        for item in value:
            yield from _payload_prose(item)


def _message_recall_query(
    message: AgentVisibleMessage,
    *,
    policy: MemoryRecallPolicy,
) -> str:
    return " ".join(" ".join(_payload_prose(message.data)).split())[
        : policy.query_char_limit
    ]


def _runtime_payload_is_user_text(message: AgentVisibleMessage) -> bool:
    """Whether this item's payload is prose worth querying.

    A Channel message always is. A record such as a mount-only `job.changed`
    or a `task.opening_brief` carries structured status; one is queried only
    when it has a top-level `text` or `content` string.
    """

    if mailbox_item_kind(message.meta.name) is MailboxItemKind.MESSAGE:
        return True
    for key in ("text", "content"):
        value = message.data.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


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


def _merge_hits(
    existing: tuple[AgentVisibleMessageMemoryHit, ...],
    extra: tuple[AgentVisibleMessageMemoryHit, ...],
    *,
    policy: MemoryRecallPolicy,
) -> tuple[AgentVisibleMessageMemoryHit, ...]:
    by_identity: dict[tuple[ContextId, str], AgentVisibleMessageMemoryHit] = {}
    for hit in (*existing, *extra):
        identity = (hit.context_id, hit.path)
        current = by_identity.get(identity)
        if current is None or hit.score > current.score:
            by_identity[identity] = hit
    ranked = sorted(
        by_identity.values(),
        key=lambda hit: (-hit.score, str(hit.context_id), hit.path),
    )
    return tuple(ranked[: policy.hit_limit])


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


async def recall_message_memory(
    message: AgentVisibleMessage,
    *,
    runtimes: Mapping[ContextId, MemoryRuntime],
    policy: MemoryRecallPolicy,
    now: datetime,
) -> tuple[AgentVisibleMessageMemoryHit, ...]:
    """Search one message's own query and return its bounded, ranked hits."""

    query = _message_recall_query(message, policy=policy)
    if not query:
        return ()
    return await _search_hits(query, runtimes=runtimes, policy=policy, now=now)


async def recall_agent_visible_message_memory(
    message: AgentVisibleMessage,
    *,
    runtimes: Mapping[ContextId, MemoryRuntime],
    policy: MemoryRecallPolicy,
    now: datetime,
) -> AgentVisibleMessage:
    """Return `message` with its own recall hits attached to `memory`."""

    hits = await recall_message_memory(
        message, runtimes=runtimes, policy=policy, now=now
    )
    return message.model_copy(update={"memory": hits})


async def recall_visible_messages_memory(
    messages: tuple[AgentVisibleMessage, ...],
    *,
    runtimes: Mapping[ContextId, MemoryRuntime],
    policy: MemoryRecallPolicy,
    now: datetime,
    task_description: str = "",
    at_task_start: bool = False,
) -> tuple[AgentVisibleMessage, ...]:
    """Attach each message's own independent recall hits, searched concurrently.

    No bound store (no memory plugin configured for the Job) passes every
    message through unchanged. RUNTIME messages whose payload is not user
    text are not queried. At Task start, one extra truncated query is taken
    from `me.task.description` and attached to the first mailbox item.
    """

    if not runtimes or not messages:
        return messages
    recalled: list[AgentVisibleMessage] = list(messages)

    async def _recall_one(index: int, message: AgentVisibleMessage) -> None:
        if not _runtime_payload_is_user_text(message):
            return
        recalled[index] = await recall_agent_visible_message_memory(
            message,
            runtimes=runtimes,
            policy=policy,
            now=now,
        )

    async with anyio.create_task_group() as task_group:
        for index, message in enumerate(messages):
            task_group.start_soon(_recall_one, index, message)
    if at_task_start and task_description.strip():
        description_hits = await _search_hits(
            task_description,
            runtimes=runtimes,
            policy=policy,
            now=now,
        )
        if description_hits:
            first = recalled[0]
            recalled[0] = first.model_copy(
                update={
                    "memory": _merge_hits(first.memory, description_hits, policy=policy)
                }
            )
    return tuple(recalled)


__all__ = [
    "MemoryRecallPolicy",
    "recall_agent_visible_message_memory",
    "recall_message_memory",
    "recall_text_memory",
    "recall_visible_messages_memory",
]
