"""Outcome D recall: skip empty runtime facts and query one Context prompt."""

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
    memory_excerpt,
)
from perdura.kernel.memory.message_recall import (
    MemoryRecallPolicy,
    recall_message_memory,
    recall_visible_messages_memory,
)
from perdura.primitive.identities import ContextId, MessageId, RuntimeComponentId

_POLICY = MemoryRecallPolicy()
_NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)
_OPENING_BRIEF_NAME = parse_message_name("task.opening_brief")
_JOB_CHANGED_NAME = parse_message_name("job.changed")
_POSTED_NAME = parse_message_name("communication.message_posted")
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


def _runtime_message(
    message_id: str,
    *,
    name: object,
    data: dict[str, object],
    authority: MessageAuthority = MessageAuthority.RUNTIME,
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:recall"),
            ),
            authority=authority,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=data,
    )


def _opening_brief_without_inputs() -> AgentVisibleMessage:
    return _runtime_message(
        "brief-1",
        name=_OPENING_BRIEF_NAME,
        data={
            "statements": [
                {
                    "contributor_id": "declared-inputs",
                    "statement": (
                        "The runtime knows of no declared input for this Run. "
                        "That states what it was given, not that no input exists."
                    ),
                    "subjects": [],
                    "subjects_not_listed": 0,
                }
            ]
        },
    )


def _mount_only_job_changed() -> AgentVisibleMessage:
    return _runtime_message(
        "changed-1",
        name=_JOB_CHANGED_NAME,
        data={"lines": [{"change": "mount"}]},
    )


def test_shipped_recall_score_threshold_is_one_half() -> None:
    assert MemoryRecallPolicy().score_threshold == 0.5


@pytest.mark.anyio
async def test_opening_brief_with_no_declared_input_is_not_queried() -> None:
    runtime = _RecordingRuntime((MemorySearchHit(record=_record("seed"), score=1.0),))

    recalled = await recall_visible_messages_memory(
        (_opening_brief_without_inputs(),),
        runtimes={_CONTEXT_ID: runtime},
        policy=_POLICY,
        now=_NOW,
    )

    assert runtime.queries == []
    assert recalled[0].memory == ()


@pytest.mark.anyio
async def test_mount_only_job_changed_is_not_queried() -> None:
    runtime = _RecordingRuntime((MemorySearchHit(record=_record("seed"), score=1.0),))

    recalled = await recall_visible_messages_memory(
        (_mount_only_job_changed(),),
        runtimes={_CONTEXT_ID: runtime},
        policy=_POLICY,
        now=_NOW,
    )

    assert runtime.queries == []
    assert recalled[0].memory == ()


@pytest.mark.anyio
async def test_run_start_issues_one_truncated_description_query() -> None:
    runtime = _RecordingRuntime((MemorySearchHit(record=_record("seed"), score=1.0),))
    description = (
        "Deploy the checklist before promoting a release. "
        "Confirm every gate. Repeat the same sentence for padding. "
    ) * 20
    assert len(description) > _POLICY.query_char_limit

    recalled = await recall_visible_messages_memory(
        (_opening_brief_without_inputs(), _mount_only_job_changed()),
        runtimes={_CONTEXT_ID: runtime},
        policy=_POLICY,
        now=_NOW,
        task_description=description,
        at_task_start=True,
    )

    assert len(runtime.queries) == 1
    query = runtime.queries[0]
    assert len(query) <= _POLICY.query_char_limit
    assert query == " ".join(description.split())[: _POLICY.query_char_limit]
    assert tuple(hit.path for hit in recalled[0].memory) == ("seed",)
    assert recalled[1].memory == ()


@pytest.mark.anyio
async def test_a_later_step_does_not_query_the_task_description() -> None:
    runtime = _RecordingRuntime()
    posted = _runtime_message(
        "inbox-1",
        name=_POSTED_NAME,
        data={"text": "user said this"},
        authority=MessageAuthority.USER,
    )

    await recall_visible_messages_memory(
        (posted,),
        runtimes={_CONTEXT_ID: runtime},
        policy=_POLICY,
        now=_NOW,
        task_description="Deploy the checklist before promoting a release.",
        at_task_start=False,
    )

    assert runtime.queries == ["user said this"]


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
    message = _runtime_message(
        "inbox-1",
        name=_POSTED_NAME,
        data={"text": "deploy checklist"},
        authority=MessageAuthority.USER,
    )

    hits = await recall_message_memory(
        message, runtimes={_CONTEXT_ID: runtime}, policy=_POLICY, now=_NOW
    )

    assert [(hit.path, hit.excerpt) for hit in hits] == [
        ("ops/deploy", memory_excerpt(matched_lines)),
        ("ops/titled", ""),
    ]
