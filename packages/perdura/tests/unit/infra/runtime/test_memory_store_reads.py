"""Native Run projections and concurrent callers share real Context memory stores.

These component traversals use canonical admission and command reducers, real
source-grant authorization and llm-wiki providers. They do not start a Host.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.agent_context import memory_index_body
from helpers.memory_authority import (
    MemorySnapshots as _Snapshots,
)
from helpers.memory_authority import (
    memory_registry as _registry,
)
from helpers.memory_authority import (
    memory_runtimes as _runtime,
)
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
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
    context_filesystem_roots,
    context_memory_root,
)
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.runtime.execution.agent_projection_binding import (
    AgentProjectionResolverFactory,
)
from perdura.infra.runtime.execution.memory_runtimes import (
    AuthorizedMemoryRuntime,
    SerializedMemoryRuntime,
)
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.plugins.builtin.llm_wiki.format import (
    first_list_item_destination,
    serialize_document,
)
from perdura.plugins.builtin.llm_wiki.store import INDEX_FILE_NAME
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
)

_OWNER = ContextId("research")
_OTHER = ContextId("planning")
_SHARED = ContextId("preferences")
_RUN = RunId("read-write")
_STEP = StepId("memory-step")
_ROOT_CONCEPT_PATH = "deploy-checklist.md"
_NESTED_CONCEPT_PATH = "ops/rollback-checklist.md"
_NESTED_CONCEPT_TITLE = "Rollback checklist"
_MAILBOX_MESSAGE_COUNT = 3


def _seed_store(root: Path) -> None:
    for path, title, description, tags, body in (
        (
            _ROOT_CONCEPT_PATH,
            "Deploy checklist",
            "Steps to run before promoting a release.",
            ("deploy",),
            "Run the deploy checklist before promoting.",
        ),
        (
            _NESTED_CONCEPT_PATH,
            _NESTED_CONCEPT_TITLE,
            "Steps to run when a release must be withdrawn.",
            ("deploy/rollback",),
            "Withdraw the release before investigating.",
        ),
    ):
        file_path = context_memory_root(root, _OWNER) / path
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
                )
            ),
            encoding="utf-8",
        )


def _message(index: int) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(f"inbox-{index}"),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:corpus-reads"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": "deploy checklist"},
    )


@pytest.mark.anyio
async def test_one_step_assembly_projects_the_seeded_store_to_both_readers(
    tmp_path: Path,
) -> None:
    _seed_store(tmp_path)
    registry = _registry()
    snapshots = _Snapshots(registry)
    memory, queries = _runtime(tmp_path, registry, snapshots)
    state = snapshots.states[_OWNER]
    run = state.run(_RUN)
    step = state.step(_STEP)
    capabilities = MagicMock(spec=RunBoundCapabilities)
    capabilities.active_skills.return_value = ()
    factory = AgentProjectionResolverFactory(
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        core_guides=lambda context_id: MessageGuideContributionRegistry(),
        configurations=queries,
        capabilities=capabilities,
        memory=memory,
        guide_owner_exclusion_factory=lambda selected,
        guides: selected.excluded_message_guide_owners,
        step_compute_seconds=60,
    )
    async with memory:
        admitted = await memory.binding(run)
        assert admitted is not None
        provider = admitted.runtimes[_OWNER]
        assert isinstance(provider, AuthorizedMemoryRuntime)
        physical_owner = provider.runtime
        resolver = factory(run=run)
        filesystem = build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=_OWNER,
            context_id=_OWNER,
            run_id=_RUN,
            roots=context_filesystem_roots(tmp_path, _OWNER),
            user_root=(context_filesystem_roots(tmp_path, _OWNER)).workspace,
        )
        plane, _assembly = await resolver.data_plane(
            state=state, step=step, filesystem=filesystem, settings=ExecutionSettings()
        )
        after_plane = memory.bound(context_id=_OWNER, run_id=_RUN)
        assert after_plane is not None
        plane_provider = after_plane.runtimes[_OWNER]
        assert isinstance(plane_provider, AuthorizedMemoryRuntime)
        assert plane_provider.runtime is physical_owner
        recalled = await resolver.recall_message_memory(
            state=state,
            step=step,
            messages=tuple(_message(index) for index in range(_MAILBOX_MESSAGE_COUNT)),
        )
        after_recall = memory.bound(context_id=_OWNER, run_id=_RUN)
        assert after_recall is not None
        recall_provider = after_recall.runtimes[_OWNER]
        assert isinstance(recall_provider, AuthorizedMemoryRuntime)
        assert recall_provider.runtime is physical_owner
    memory_index = memory_index_body(plane)
    assert memory_index is not None
    assert _ROOT_CONCEPT_PATH not in memory_index
    assert _NESTED_CONCEPT_TITLE not in memory_index
    assert len(recalled) == _MAILBOX_MESSAGE_COUNT
    assert [tuple(hit.path for hit in message.memory) for message in recalled] == [
        (_ROOT_CONCEPT_PATH, _NESTED_CONCEPT_PATH)
    ] * _MAILBOX_MESSAGE_COUNT


@pytest.mark.anyio
async def test_two_running_contexts_share_the_granted_store_without_lost_writes(
    tmp_path: Path,
) -> None:
    registry = _registry()
    snapshots = _Snapshots(registry)
    memory, _queries = _runtime(tmp_path, registry, snapshots)
    reader_failures: list[Exception] = []
    writers_done = anyio.Event()
    reads = 0
    async with memory:
        reached = []
        for owner in (_OWNER, _OTHER):
            bound = await memory.binding(snapshots.states[owner].run(_RUN))
            assert bound is not None
            reached.append(bound.runtimes[_SHARED])
        first, second = reached
        assert isinstance(first, AuthorizedMemoryRuntime)
        assert isinstance(second, AuthorizedMemoryRuntime)
        assert first is not second
        assert first.runtime is second.runtime
        assert isinstance(first.runtime, SerializedMemoryRuntime)
        assert first.root == context_memory_root(tmp_path, _SHARED)

        async def write_twenty(caller_index: int) -> None:
            for index in range(20):
                await reached[caller_index].upsert(
                    MemoryRecord(
                        path=f"preferences/caller{caller_index}-{index:02d}.md",
                        type=MemoryConceptType.INSIGHT.value,
                        title=f"Preference {caller_index}-{index:02d}",
                        content=f"The user prefers setting {index:02d}.",
                        description="Use when choosing a setting for the user",
                    )
                )
                await anyio.sleep(0)

        async def read_until_the_writers_finish() -> None:
            nonlocal reads
            while not writers_done.is_set():
                try:
                    await first.build_context_snapshot()
                    reads += 1
                except Exception as error:
                    reader_failures.append(error)
                await anyio.sleep(0)

        async with anyio.create_task_group() as readers:
            readers.start_soon(read_until_the_writers_finish)
            async with anyio.create_task_group() as writers:
                writers.start_soon(write_twenty, 0)
                writers.start_soon(write_twenty, 1)
            writers_done.set()
        listed = (first.root / "preferences" / INDEX_FILE_NAME).read_text(
            encoding="utf-8"
        )
        destinations = [
            first_list_item_destination(line)
            for line in listed.splitlines()
            if first_list_item_destination(line) is not None
        ]
        assert sorted(destinations) == sorted(
            f"caller{caller_index}-{index:02d}.md"
            for caller_index in (0, 1)
            for index in range(20)
        )
        assert reader_failures == []
        assert reads > 0
        files = [
            path.relative_to(first.root).as_posix()
            for path in first.root.rglob("*")
            if path.is_file()
        ]
        assert sorted(files) == sorted(
            ["index.md", "preferences/index.md"]
            + [
                f"preferences/caller{caller_index}-{index:02d}.md"
                for caller_index in (0, 1)
                for index in range(20)
            ]
        )
