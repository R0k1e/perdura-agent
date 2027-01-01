"""Real Context memory projections share a held disk-backed provider index."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from shutil import copytree

import pytest
from helpers.memory_authority import (
    MEMORY_OWNER,
    memory_contexts,
    memory_registry,
    memory_runtimes,
)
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
from perdura.abi.plugin.memory_records import MemoryConceptType, MemoryRecord
from perdura.infra.persistence.context.layout import (
    context_memory_root,
)
from perdura.infra.runtime.execution.memory_runtimes import BoundMemory
from perdura.kernel.memory.message_recall import recall_text_memory
from perdura.plugins.builtin.llm_wiki.format import serialize_document
from perdura.primitive.identities import (
    MessageId,
    RuntimeComponentId,
)

_DEPLOY_CONCEPT_PATH = "ops/deploy-checklist.md"
_CHINESE_CONCEPT_PATH = "ops/fabu-liucheng.md"
_DEPLOY_TAGS = ("deploy",)
_MAILBOX_MESSAGE_COUNT = 3


def _seed_concept(
    instance_root: Path,
    *,
    path: str,
    title: str,
    description: str,
    tags: tuple[str, ...],
    body: str,
    stale_after: datetime | None = None,
) -> None:
    """Stage ordinary OKF bytes before the actual Context identity is admitted."""
    file_path = instance_root / "seed" / path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(
        serialize_document(
            MemoryRecord(
                path=path,
                type=MemoryConceptType.INSIGHT.value,
                title=title,
                description=description,
                resource="run:seed",
                tags=tags,
                content=body,
                stale_after=stale_after,
            )
        ),
        encoding="utf-8",
    )


@asynccontextmanager
async def _reading(instance_root: Path) -> AsyncIterator[BoundMemory]:
    registry = memory_registry()
    async with memory_contexts(registry) as snapshots:
        memory, _queries = memory_runtimes(instance_root, registry, snapshots)
        memory_root = context_memory_root(instance_root, MEMORY_OWNER)
        copytree(instance_root / "seed", memory_root, dirs_exist_ok=True)
        async with memory:
            binding = await memory.native_binding(snapshots.caller(MEMORY_OWNER))
            assert binding is not None
            assert binding.runtimes[MEMORY_OWNER].root == memory_root
            yield binding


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


async def _recall(
    instance_root: Path,
    messages: tuple[AgentVisibleMessage, ...],
    *,
    started_at: float = 5,
) -> tuple[AgentVisibleMessage, ...]:
    selected_root = instance_root / f"step-at-{started_at}"
    copytree(instance_root / "seed", selected_root / "seed", dirs_exist_ok=True)
    async with _reading(selected_root) as binding:
        recalled = []
        for message in messages:
            hits = await recall_text_memory(
                str(message.data["text"]),
                runtimes=binding.runtimes,
                policy=binding.recall_policy,
                now=datetime.fromtimestamp(started_at, UTC),
            )
            recalled.append(message.model_copy(update={"memory": hits}))
        return tuple(recalled)


@pytest.mark.anyio
async def test_a_posted_message_recalls_the_seeded_concept(tmp_path: Path) -> None:
    job_root = tmp_path / "job-1"
    _seed_concept(
        job_root,
        path=_DEPLOY_CONCEPT_PATH,
        title="Deploy checklist",
        description="Steps to run before promoting a release.",
        tags=_DEPLOY_TAGS,
        body="Run the deploy checklist before promoting.",
    )

    recalled = await _recall(job_root, (_message("inbox-1", "deploy checklist"),))

    assert len(recalled) == 1
    hits = recalled[0].memory
    assert tuple(hit.path for hit in hits) == (_DEPLOY_CONCEPT_PATH,)
    assert hits[0].title == "Deploy checklist"
    assert hits[0].tags == _DEPLOY_TAGS


@pytest.mark.anyio
async def test_recall_attaches_only_to_the_message_whose_query_matched(
    tmp_path: Path,
) -> None:
    job_root = tmp_path / "job-2"
    _seed_concept(
        job_root,
        path=_DEPLOY_CONCEPT_PATH,
        title="Deploy checklist",
        description="Steps to run before promoting a release.",
        tags=_DEPLOY_TAGS,
        body="Run the deploy checklist before promoting.",
    )

    recalled = await _recall(
        job_root,
        (_message("inbox-1", "deploy checklist"), _message("inbox-2", "unrelated")),
    )

    matched, unmatched = recalled
    assert tuple(hit.path for hit in matched.memory) == (_DEPLOY_CONCEPT_PATH,)
    assert unmatched.memory == ()


@pytest.mark.anyio
async def test_a_chinese_query_recalls_a_chinese_concept(tmp_path: Path) -> None:
    job_root = tmp_path / "job-3"
    _seed_concept(
        job_root,
        path=_CHINESE_CONCEPT_PATH,
        title="部署检查清单",
        description="上线之前必须逐项确认的部署步骤。",
        tags=("部署",),
        body="上线前请逐项确认部署检查清单。",
    )

    recalled = await _recall(job_root, (_message("inbox-1", "部署检查清单"),))

    assert tuple(hit.path for hit in recalled[0].memory) == (_CHINESE_CONCEPT_PATH,)


def _epoch(year: int, month: int, day: int) -> float:
    return datetime(year, month, day, 12, tzinfo=UTC).timestamp()


@pytest.mark.anyio
async def test_a_recalled_concept_is_judged_stale_at_the_start_of_its_step(
    tmp_path: Path,
) -> None:
    job_root = tmp_path / "job-4"
    _seed_concept(
        job_root,
        path=_DEPLOY_CONCEPT_PATH,
        title="Deploy checklist",
        description="Steps to run before promoting a release.",
        tags=_DEPLOY_TAGS,
        body="Run the deploy checklist before promoting.",
        stale_after=datetime(2026, 9, 21, 18, tzinfo=UTC),
    )
    message = _message("inbox-1", "deploy checklist")

    on_the_day = await _recall(job_root, (message,), started_at=_epoch(2026, 9, 21))
    two_days_later = await _recall(job_root, (message,), started_at=_epoch(2026, 9, 23))

    assert [hit.markers for hit in on_the_day[0].memory] == [()]
    assert [hit.markers for hit in two_days_later[0].memory] == [
        ("stale since 2026-09-21T18:00:00Z",)
    ]
