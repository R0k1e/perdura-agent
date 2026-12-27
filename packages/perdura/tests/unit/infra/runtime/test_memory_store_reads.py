"""Running code of Contexts and concurrent callers share real Context memory stores.

These component traversals use canonical admission and stored Contexts, real
source-grant authorization and llm-wiki providers. They do not start a Host.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import TaskStatus
from helpers.memory_authority import memory_contexts
from helpers.memory_authority import (
    memory_registry as _registry,
)
from helpers.memory_authority import (
    memory_runtimes as _runtime,
)
from perdura.abi.plugin.memory_records import MemoryConceptType, MemoryRecord
from perdura.infra.persistence.context.layout import (
    context_memory_root,
)
from perdura.infra.runtime.execution.memory_runtimes import (
    AuthorizedMemoryRuntime,
    SerializedMemoryRuntime,
)
from perdura.plugins.builtin.llm_wiki.format import (
    first_list_item_destination,
    serialize_document,
)
from perdura.plugins.builtin.llm_wiki.store import INDEX_FILE_NAME
from perdura.primitive.identities import (
    ContextId,
    StepId,
)

_OWNER = ContextId("research")
_OTHER = ContextId("planning")
_SHARED = ContextId("preferences")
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


@pytest.mark.anyio
async def test_two_running_contexts_share_the_granted_store_without_lost_writes(
    tmp_path: Path,
) -> None:
    registry = _registry()
    async with memory_contexts(registry) as snapshots:
        memory, _queries = _runtime(tmp_path, registry, snapshots)
        reader_failures: list[Exception] = []
        writers_done = anyio.Event()
        reads = 0
        async with memory:
            reached = []
            for owner in (_OWNER, _OTHER):
                bound = await memory.native_binding(snapshots.caller(owner))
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


@pytest.mark.anyio
@pytest.mark.parametrize("store_in_use", [False, True])
async def test_a_release_with_no_time_left_is_abandoned_only_when_it_must_wait(
    store_in_use: bool,
) -> None:
    released: list[str] = []
    store = AsyncMock(spec=SerializedMemoryRuntime)
    store.shutdown.side_effect = lambda: released.append("store")
    lock = anyio.Lock()
    runtime = SerializedMemoryRuntime(store, _OWNER, lock)
    leave = anyio.Event()

    async def use_the_store(*, task_status: TaskStatus[None]) -> None:
        async with lock:
            task_status.started()
            await leave.wait()

    async with anyio.create_task_group() as tasks:
        if store_in_use:
            await tasks.start(use_the_store)
        with pytest.raises(TimeoutError) if store_in_use else nullcontext():
            with anyio.fail_after(0, shield=True):
                await runtime.shutdown()
        leave.set()

    assert released == ([] if store_in_use else ["store"])
    assert not lock.locked()
