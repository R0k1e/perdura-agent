"""A vanished workspace file is not a followable concept resource."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import MemoryConceptType
from perdura.plugins.builtin.llm_wiki.memory_driver import MemoryDriver, WriteMemoryTool
from perdura.primitive.identities import ContextId, OperationId, RunId

_CONTEXT_ID = ContextId("memory-resource")
_RUN_ID = RunId("5108f9d23165f7c82ef400de")
_OPERATION_ID = OperationId("memory-call")
_VANISHED = "/path/to/deleted/transcript.md"


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


@dataclass(frozen=True)
class _KernelCtx:
    memory_runtime: MemoryRuntime | None
    context_id: ContextId = _CONTEXT_ID
    run_id: RunId = _RUN_ID
    operation_id: OperationId = _OPERATION_ID
    context_lineage: tuple[ContextId, ...] = (_CONTEXT_ID,)
    workspace_context_id: ContextId | None = None

    def resolve_memory_runtime(self, owner: ContextId) -> MemoryRuntime | None:
        return self.memory_runtime if owner == self.context_id else None

    def memory_context_ids(self) -> tuple[ContextId, ...]:
        return (self.context_id,)

    async def authorize_memory(self, owner: ContextId, access: FileAccess) -> None:
        assert owner == self.context_id
        assert access is FileAccess.READ_WRITE


class _SandboxCtx:
    def __init__(self, driver: MemoryDriver, *, kernel_ctx: _KernelCtx) -> None:
        self._driver = driver
        self._kernel_ctx = kernel_ctx

    async def sys_call(self, op: str, args: dict[str, object] | None = None) -> object:
        providers = {
            registration.name: registration.provider
            for registration in self._driver.ops()
        }
        return await providers[op](dict(args or {}), self._kernel_ctx)

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        del path, sha256


def _write_tool(tmp_path: Path) -> WriteMemoryTool:
    root = tmp_path / "context-memory"
    root.mkdir(parents=True, exist_ok=True)
    ctx = _SandboxCtx(
        MemoryDriver(),
        kernel_ctx=_KernelCtx(
            memory_runtime=AuthorizedMemoryStore(
                root,
                implementations=builtin_implementations("llm-wiki"),
                context_id=_CONTEXT_ID,
            )
        ),
    )
    set_sandbox_ctx(ctx)
    tool = WriteMemoryTool()
    tool.setup(ctx)
    return tool


@pytest.mark.asyncio
async def test_a_vanished_workspace_file_is_not_a_followable_resource(
    tmp_path: Path,
) -> None:
    tool = _write_tool(tmp_path)

    with pytest.raises(ValueError) as error:
        await tool(
            path="notes/deleted-transcript.md",
            type=MemoryConceptType.INSIGHT,
            title="Deleted transcript",
            content="The transcript is gone.",
            description="Use when the transcript is asked for.",
            resource=_VANISHED,
        )

    assert isinstance(error.value, OperationRefused)
    assert error.value.details["resource"] == _VANISHED
    assert not (
        tmp_path / "context-memory" / "notes" / "deleted-transcript.md"
    ).exists()


@pytest.mark.asyncio
async def test_a_message_source_resource_remains_allowed(tmp_path: Path) -> None:
    tool = _write_tool(tmp_path)

    entry = await tool(
        path="preferences/conclusion-first.md",
        type=MemoryConceptType.INSIGHT,
        title="Conclusion first",
        content="Give the conclusion first.",
        description="Use when answering the Requester.",
        sources=[
            {
                "id": "origin",
                "resource": "message:01J8XQ4M7B9K2VNPZR3TDYW6HC",
            }
        ],
    )

    assert entry == "preferences/conclusion-first.md"
    record = await AuthorizedMemoryStore(
        tmp_path / "context-memory",
        implementations=builtin_implementations("llm-wiki"),
        context_id=_CONTEXT_ID,
    ).get("preferences/conclusion-first.md")
    assert record.resource == ""
    assert record.sources[0].resource == "message:01J8XQ4M7B9K2VNPZR3TDYW6HC"


@pytest.mark.asyncio
async def test_default_concept_resource_stays_empty(tmp_path: Path) -> None:
    tool = _write_tool(tmp_path)

    await tool(
        path="notes/empty-resource.md",
        type=MemoryConceptType.INSIGHT,
        title="No resource",
        content="Nothing to follow.",
        description="Use when nothing needs following.",
    )

    record = await AuthorizedMemoryStore(
        tmp_path / "context-memory",
        implementations=builtin_implementations("llm-wiki"),
        context_id=_CONTEXT_ID,
    ).get("notes/empty-resource.md")
    assert record.resource == ""
