"""The memory tool surface, driven end to end against a real store on disk.

Every call here crosses the boundary the Agent's calls cross: a module-level
tool or a handle method issues one named `memory.*` kernel operation, the driver
executes it against the runtime that Context holds, and the bytes land in a real OKF
store under that Context's shared memory root. Nothing between the tool and the filesystem is
replaced by a double, so a defect anywhere along that path fails here.

Each Context has one memory store; a concept path carries no leading segment
naming a second store.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.namespace import ITaskExecutionNamespace
from perdura.abi.execution.syscall import (
    OperationFailed,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import (
    MemoryConceptType,
    MemoryRecord,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.specification import ToolEffect, ToolGist
from perdura.infra.persistence.context.layout import context_memory_root
from perdura.plugins.builtin.llm_wiki.memory_driver import (
    MemoryDriver,
    ReadMemoryTool,
    SearchMemoryTool,
    WriteMemoryTool,
)
from perdura.plugins.builtin.llm_wiki.store import INDEX_FILE_NAME
from perdura.primitive.identities import ContextId, OperationId, RunId


class _SandboxContextBase:
    """Agent-side sandbox surface shared by every memory context in this file."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    async def sys_call(
        self,
        op: str,
        args: dict[str, object] | None = None,
    ) -> object:
        raise NotImplementedError

    @property
    def namespace_ref(self) -> ITaskExecutionNamespace | None:
        return None

    @property
    def tool_docs_snapshot(self) -> ToolDocsSnapshot | None:
        return None

    @property
    def timezone_name(self) -> str | None:
        return None

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        del path, sha256


class _MemoryKernelContext:
    """Kernel-side step context the durable memory operations execute against."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        memory_root: Path,
        memory_runtime: MemoryRuntime,
    ) -> None:
        self.context_id = context_id
        self.run_id = run_id
        self.operation_id = OperationId("memory-call")
        # Root first: the writer is its own workspace root here.
        self.context_lineage = (context_id,)
        self.workspace_context_id = None
        self._memory_root = memory_root
        self._memory_runtime = memory_runtime

    def resolve_memory_runtime(self, owner: ContextId) -> MemoryRuntime | None:
        return self._memory_runtime if owner == self.context_id else None

    def memory_context_ids(self) -> tuple[ContextId, ...]:
        return (self.context_id,)

    async def authorize_memory(self, owner: ContextId, access: FileAccess) -> None:
        assert owner == self.context_id
        assert access in (FileAccess.READ_ONLY, FileAccess.READ_WRITE)

    @property
    def shared_dir(self) -> Path:
        return self._memory_root.parent

    @property
    def workdir(self) -> Path:
        return self._memory_root.parent / "workspace"


class _DurableMemoryContext(_SandboxContextBase):
    """Agent sandbox context wired onto one Context's real durable memory store."""

    def __init__(
        self, *, instance_root: Path, context_id: ContextId, run_id: RunId
    ) -> None:
        super().__init__()
        self.context_id = context_id
        self.run_id = run_id
        self.root = context_memory_root(instance_root, context_id)
        self.store = AuthorizedMemoryStore(
            implementations=builtin_implementations("llm-wiki"), context_id=context_id
        ).bind_runtime(root=self.root, context_id=context_id)
        self._operations = {
            registration.name: registration.provider
            for registration in MemoryDriver().ops()
        }
        self._kernel_ctx = _MemoryKernelContext(
            context_id=context_id,
            run_id=run_id,
            memory_root=self.root,
            memory_runtime=self.store,
        )

    @property
    def workdir(self) -> str:
        return str(self.root.parent / "workspace")

    async def sys_call(
        self,
        op: str,
        args: dict[str, object] | None = None,
    ) -> object:
        arguments: dict[str, object] = dict(args or {})
        self.calls.append((op, arguments))
        provider = self._operations[op]
        return await provider(arguments, self._kernel_ctx)

    def stored_concept_paths(self) -> frozenset[str]:
        """Every concept in the runtime's authoritative indexed state."""

        return frozenset(record.path for record in self.store.indexed_records())

    def file_for(self, location: str) -> Path:
        name = location if location.endswith(".md") else f"{location}.md"
        return (self.root / name).resolve()


@dataclass(frozen=True)
class _MemoryJobs:
    """Open Context memory stores that are shut down when the test ends."""

    root: Path
    resources: AsyncExitStack

    async def open(self, owner: str) -> _DurableMemoryContext:
        context_id = ContextId(f"context-{owner}")
        context = _DurableMemoryContext(
            instance_root=self.root,
            context_id=context_id,
            run_id=RunId(f"run-{owner}"),
        )
        await context.store.initialize()
        self.resources.push_async_callback(context.store.shutdown)
        return context


@pytest.fixture
async def memory_jobs(tmp_path: Path) -> AsyncIterator[_MemoryJobs]:
    async with AsyncExitStack() as resources:
        yield _MemoryJobs(root=tmp_path, resources=resources)


def _write_tool(
    context: _DurableMemoryContext,
) -> Callable[..., Awaitable[str]]:
    tool = WriteMemoryTool()
    tool.setup(context)
    return tool


def _search_tool(
    context: _DurableMemoryContext,
) -> Callable[..., Awaitable[list[dict[str, object]]]]:
    tool = SearchMemoryTool()
    tool.setup(context)
    return tool


def _read_tool(
    context: _DurableMemoryContext,
) -> Callable[..., Awaitable[dict[str, object]]]:
    tool = ReadMemoryTool()
    tool.setup(context)
    return partial(tool, context=AgentHandle(context_id=context.context_id))


async def _write_concept(
    context: _DurableMemoryContext,
    *,
    path: str,
    title: str,
    content: str,
    description: str = "Use when this concept is needed.",
    tags: list[str] | None = None,
) -> str:
    name = path if path.endswith(".md") else f"{path}.md"
    return await _write_tool(context)(
        name,
        content,
        type=MemoryConceptType.INSIGHT,
        title=title,
        description=description,
        tags=tags,
    )


@pytest.mark.asyncio
async def test_a_written_concept_is_durable_across_a_fresh_binding(
    memory_jobs: _MemoryJobs,
) -> None:
    """A successful write survives a fresh runtime bound over the same root."""

    context = await memory_jobs.open("alpha")
    written = await _write_concept(
        context,
        path="ops/durable-guidance",
        title="Durable runtime guidance",
        content="Prefer the durable result.",
        tags=["runtime"],
    )

    rebound = await memory_jobs.open("alpha")
    reread = await _read_tool(rebound)("ops/durable-guidance.md")

    assert written == "ops/durable-guidance.md"
    assert "ops/durable-guidance.md" in context.stored_concept_paths()
    assert reread["content"] == "Prefer the durable result."
    assert reread["title"] == "Durable runtime guidance"
    assert reread["tags"] == ["runtime"]
    assert reread["type"] == MemoryConceptType.INSIGHT.value
    # The author records the Run that wrote the concept.
    assert reread["generated"] is not None
    assert reread["generated"]["by"] == (
        f"process:context-{context.context_id}/run-{context.run_id}"
    )


@pytest.mark.asyncio
async def test_pathlib_rewrites_keep_the_concept_identity(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    path = "runtime-guidance"
    written = await _write_concept(
        context,
        path=path,
        title="Runtime guidance",
        content="Use the durable result.",
        tags=["runtime"],
    )
    name = path if path.endswith(".md") else f"{path}.md"
    before = await _read_tool(context)(name)
    document = context.file_for(written)
    rewritten = document.read_text(encoding="utf-8").replace(
        "title: Runtime guidance", "title: Updated guidance", 1
    )
    rewritten = rewritten.replace("Use the durable result.", "Updated body", 1)
    document.write_text(rewritten, encoding="utf-8")
    after = await _read_tool(context)(name)

    assert before["title"] == "Runtime guidance"
    assert after["content"].strip() == "Updated body"
    assert after["title"] == "Updated guidance"
    assert after["tags"] == ["runtime"]
    assert written == name
    assert after["path"] == name
    assert context.stored_concept_paths() == frozenset({name})


@pytest.mark.asyncio
async def test_search_reaches_only_this_contexts_own_store(
    memory_jobs: _MemoryJobs,
) -> None:
    alpha = await memory_jobs.open("alpha")
    beta = await memory_jobs.open("beta")
    await _write_concept(
        alpha,
        path="alpha-guidance",
        title="Alpha guidance",
        content="alpha body",
    )
    await _write_concept(
        beta,
        path="beta-guidance",
        title="Beta guidance",
        content="beta body",
    )

    alpha_matches = await _search_tool(alpha)(
        "guidance",
        type=MemoryConceptType.INSIGHT.value,
        limit=10,
    )
    beta_matches = await _search_tool(beta)(
        "guidance",
        type=MemoryConceptType.INSIGHT.value,
        limit=10,
    )

    assert [hit["path"] for hit in alpha_matches] == ["alpha-guidance.md"]
    assert [hit["path"] for hit in beta_matches] == ["beta-guidance.md"]


@pytest.mark.asyncio
async def test_read_reaches_only_this_contexts_own_store(
    memory_jobs: _MemoryJobs,
) -> None:
    alpha = await memory_jobs.open("alpha")
    beta = await memory_jobs.open("beta")
    await _write_concept(
        alpha,
        path="alpha-guidance",
        title="Alpha guidance",
        content="alpha body",
    )
    await _write_concept(
        beta,
        path="beta-guidance",
        title="Beta guidance",
        content="beta private body",
    )

    own = await _read_tool(alpha)("alpha-guidance.md")

    assert own["content"] == "alpha body"
    with pytest.raises(LookupError):
        await _read_tool(alpha)("beta-guidance.md")


@pytest.mark.asyncio
async def test_a_concept_answers_to_one_path_across_write_search_and_read(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    path = "ops/stable-guidance"
    written = await _write_concept(
        context,
        path=path,
        title="Stable guidance",
        content="stable body",
    )

    name = path if path.endswith(".md") else f"{path}.md"
    matches = await _search_tool(context)("Stable guidance", limit=10)
    read_back = await _read_tool(context)(name)

    assert written == name
    assert [hit["path"] for hit in matches] == [name]
    assert read_back["path"] == name


@pytest.mark.asyncio
async def test_search_restricted_to_a_path_prefix_returns_that_subtree(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    inside = "ops/scoped-guidance"
    outside = "notes/scoped-guidance"
    await _write_concept(
        context, path=inside, title="Scoped guidance", content="scoped body"
    )
    await _write_concept(
        context, path=outside, title="Scoped guidance", content="scoped body"
    )

    scoped = await _search_tool(context)(
        "Scoped guidance",
        context=AgentHandle(context_id=context.context_id),
        path_prefix="ops/",
        limit=10,
    )

    assert [hit["path"] for hit in scoped] == ["ops/scoped-guidance.md"]


@pytest.mark.asyncio
async def test_paginated_search_returns_the_documented_pages(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    for index in range(3):
        await _write_concept(
            context,
            path=f"paged/guidance-{index}",
            title=f"Paged guidance {index}",
            content=f"paged body {index}",
        )
    search = _search_tool(context)

    first_page = await search("Paged guidance", limit=2, offset=0)
    second_page = await search("Paged guidance", limit=2, offset=2)

    first_paths = frozenset(str(hit["path"]) for hit in first_page)
    second_paths = frozenset(str(hit["path"]) for hit in second_page)
    assert len(first_page) == 2
    assert len(second_page) == 1
    assert not first_paths & second_paths
    assert first_paths | second_paths == context.stored_concept_paths()


@pytest.mark.asyncio
async def test_search_without_matches_returns_the_documented_empty_result(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    await _write_concept(
        context,
        path="present-guidance",
        title="Present guidance",
        content="present body",
    )

    matches = await _search_tool(context)("absent-topic-token", limit=10)

    assert matches == []


@pytest.mark.asyncio
async def test_a_deleted_concept_is_unavailable_to_subsequent_reads(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    entry = await _write_concept(
        context,
        path="transient-guidance",
        title="Transient guidance",
        content="transient body",
    )

    context.file_for(entry).unlink()

    with pytest.raises(LookupError):
        await _read_tool(context)("transient-guidance.md")
    assert context.stored_concept_paths() == frozenset()


@pytest.mark.asyncio
async def test_a_path_naming_no_concept_fails_without_partial_mutation(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    await _write_concept(
        context,
        path="kept-guidance",
        title="Kept guidance",
        content="kept body",
    )
    before = context.stored_concept_paths()

    with pytest.raises(LookupError) as failure:
        await _read_tool(context)("never-written.md")

    assert "never-written.md" in str(failure.value)
    assert context.stored_concept_paths() == before


@pytest.mark.asyncio
async def test_a_blank_path_fails_without_partial_mutation(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    await _write_concept(
        context,
        path="kept-guidance",
        title="Kept guidance",
        content="kept body",
    )
    before = context.stored_concept_paths()

    with pytest.raises(ValueError):
        await _read_tool(context)("")

    assert context.stored_concept_paths() == before


@pytest.mark.asyncio
async def test_a_foreign_path_fails_without_mutation_or_content_leakage(
    memory_jobs: _MemoryJobs,
) -> None:
    alpha = await memory_jobs.open("alpha")
    beta = await memory_jobs.open("beta")
    await _write_concept(
        beta,
        path="beta-guidance",
        title="Beta guidance",
        content="beta confidential body",
    )
    alpha_before = alpha.stored_concept_paths()
    beta_before = beta.stored_concept_paths()

    with pytest.raises(LookupError) as failure:
        await _read_tool(alpha)("beta-guidance.md")

    _value_to_redact_1 = "beta confidential body"
    assert _value_to_redact_1 not in str(failure.value)
    assert alpha.stored_concept_paths() == alpha_before
    assert beta.stored_concept_paths() == beta_before
    assert (await _read_tool(beta)("beta-guidance.md"))[
        "content"
    ] == "beta confidential body"


@pytest.mark.asyncio
async def test_the_memory_tool_boundary_performs_no_automatic_recall(
    memory_jobs: _MemoryJobs,
) -> None:
    """Only the operations the Agent explicitly named cross the Tool boundary."""

    context = await memory_jobs.open("alpha")
    await _write_concept(
        context,
        path="explicit-guidance",
        title="Explicit guidance",
        content="explicit body",
    )
    await _read_tool(context)("explicit-guidance.md")

    assert [operation for operation, _ in context.calls] == [
        "memory.write_entry",
        "memory.read_entry",
    ]


@pytest.mark.asyncio
async def test_context_memory_writes_under_its_owner_root(
    tmp_path: Path,
) -> None:
    """A Context's memory store puts its bytes below its own stable root.

    The Context identity is the store owner, so the root used to resolve its
    Memory Index links is the directory where the bytes land.
    """

    context_id = ContextId("deploy-context")
    memory_root = context_memory_root(tmp_path, context_id)

    bound = AuthorizedMemoryStore(
        implementations=builtin_implementations("llm-wiki"), context_id=context_id
    ).bind_runtime(root=memory_root, context_id=context_id)
    await bound.initialize()
    try:
        await bound.upsert(
            MemoryRecord(
                path="deploy-runbook.md",
                type=MemoryConceptType.INSIGHT.value,
                title="Deploy runbook",
                content="step one",
                description="Use when deploying.",
            )
        )
    finally:
        await bound.shutdown()

    written = sorted(
        path.relative_to(tmp_path).as_posix()
        for path in (
            memory_root / "deploy-runbook.md",
            memory_root / INDEX_FILE_NAME,
        )
        if path.is_file()
    )
    # The concept, and the single file perdura generates in the store beside it.
    assert written == [
        memory_root.relative_to(tmp_path).as_posix() + "/deploy-runbook.md",
        memory_root.relative_to(tmp_path).as_posix() + f"/{INDEX_FILE_NAME}",
    ]
    assert (
        (memory_root / "deploy-runbook.md")
        .read_text(encoding="utf-8")
        .startswith("---")
    )


@pytest.mark.asyncio
async def test_a_read_row_is_the_concept_with_its_whole_body(
    memory_jobs: _MemoryJobs,
) -> None:
    """READ-SHOWS-001: wiki.read's row is the concept; a write's row is its path."""

    context = await memory_jobs.open("alpha")
    body = "".join(f"Step {number}: check the release notes.\n" for number in range(60))
    written = await _write_concept(
        context, path="ops/long-guidance", title="Long guidance", content=body
    )
    read = ReadMemoryTool()
    read.setup(context)

    record = await read(
        "ops/long-guidance.md",
        context=AgentHandle(context_id=context.context_id),
    )

    assert read.spec.gist is ToolGist.VALUE
    assert isinstance(record, dict)
    stored = record["content"]
    assert isinstance(stored, str)
    assert stored.strip() == body.strip(), "the row carries the whole body"
    assert written == "ops/long-guidance.md"


@pytest.mark.asyncio
async def test_a_search_row_is_every_path_it_found(
    memory_jobs: _MemoryJobs,
) -> None:
    context = await memory_jobs.open("alpha")
    for index in range(8):
        await _write_concept(
            context,
            path=f"listed/guidance-{index}",
            title=f"Listed guidance {index}",
            content=f"listed body {index}",
        )
    search = SearchMemoryTool()
    search.setup(context)

    found = await search("Listed guidance", limit=10)
    nothing = await search("absent-topic-token", limit=10)

    assert search.spec.gist is ToolGist.VALUE
    assert isinstance(found, list) and len(found) == 8
    assert all(
        isinstance(hit["path"], str) and str(hit["path"]).endswith(".md")
        for hit in found
    )
    assert nothing == []


@pytest.mark.anyio
@pytest.mark.parametrize("category", [*SyscallErrorCategory])
async def test_only_a_refused_permission_names_no_other_way_to_save(
    category: SyscallErrorCategory,
) -> None:
    class _Refusing(_SandboxContextBase):
        async def sys_call(
            self, op: str, args: dict[str, object] | None = None
        ) -> object:
            raise OperationFailed(
                SyscallError(
                    category=category,
                    code=SyscallErrorCode("fixture_refusal"),
                    developer=DeveloperDiagnostic(summary="fixture"),
                    agent_sentence="The store refused it.",
                    details={},
                )
            )

    tool = WriteMemoryTool()
    tool.setup(_Refusing())
    with pytest.raises(OperationFailed) as failure:
        await tool("fact.md", "A fact.", scope="personal")
    told = str(failure.value)
    assert told.startswith("The store refused it.")
    assert "not saved" in told
    assert ("me.userdir/memory" in told) is (
        category is not SyscallErrorCategory.POLICY
    )
