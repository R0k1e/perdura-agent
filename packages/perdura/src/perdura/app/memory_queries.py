"""Authorized reads of live Context memory, distinct from recorded Step recall."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
)
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import memory_record_markers
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result,
)
from perdura.contracts.dashboard.context_memory import (
    DashboardContextMemoryConceptView,
    DashboardContextMemoryView,
)
from perdura.primitive.identities import ContextId
from returns.result import Result


@dataclass(frozen=True)
class ContextMemoryRead:
    runtime: MemoryRuntime | None
    memory_root: str | None


class ContextMemoryReadPort(Protocol):
    async def read(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextMemoryRead: ...


class MemoryApplicationService(Protocol):
    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextMemoryView, BoundaryError]: ...
    async def concept(
        self, call: BoundaryCallContext, context_id: ContextId, path: str
    ) -> Result[DashboardContextMemoryConceptView, BoundaryError]: ...


class MemoryQueries:
    def __init__(self, port: ContextMemoryReadPort) -> None:
        self._port = port

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextMemoryView, BoundaryError]:
        async def read() -> DashboardContextMemoryView:
            view = await self._port.read(call, context_id)
            runtime = view.runtime
            snapshot = (
                None if runtime is None else await runtime.build_context_snapshot()
            )
            text = None if snapshot is None else snapshot.prompt_text
            return DashboardContextMemoryView(
                context_id=context_id,
                available=view.memory_root is not None,
                memory_root=view.memory_root,
                section=None
                if not text
                else AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
                    title="Memory Index",
                    body=text,
                    placement=SectionPlacement.DEFINITION,
                ),
            )

        return await boundary_result(read)

    async def concept(
        self, call: BoundaryCallContext, context_id: ContextId, path: str
    ) -> Result[DashboardContextMemoryConceptView, BoundaryError]:
        async def read() -> DashboardContextMemoryConceptView:
            runtime = (await self._port.read(call, context_id)).runtime
            if runtime is None:
                raise LookupError("Context has no bound memory provider")
            record = await runtime.get(path)
            return DashboardContextMemoryConceptView.from_record(
                record,
                context_id=context_id,
                markers=memory_record_markers(record, now=datetime.now(UTC)),
            )

        return await boundary_result(read)
