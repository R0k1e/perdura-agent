"""Count persisted reads beneath the existing native query protocols."""

from collections.abc import Mapping
from dataclasses import dataclass, field

from perdura.abi.execution.syscall import OperationRecord, StepOperationOrigin
from perdura.abi.notice.message import Message
from perdura.abi.observability import (
    AttentionGroupView,
    RuntimeStatsView,
    SpanRecord,
    StoreBytesView,
    TraceSummary,
    UsageView,
)
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.handle_contract_port import HandleContractReadPort
from perdura.contracts.dashboard.contexts import DashboardContextApplicationView
from perdura.infra.runtime.handle_contracts import DeclaredHandleContracts
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.change_coverage import (
    ContextChangeCoverage,
    ContextChangeCursor,
    ContextReadSnapshot,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.resource.models import ResourceRecord
from perdura.kernel.run.models import RunRecord
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    RequestId,
    ResourceId,
    RunId,
    SchemaVersion,
)

from helpers.long_context_history import MODEL_ID, LongContext


def call_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("long-context-read"),
        principal_id="local:operator",
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


@dataclass
class LongContextStepReads:
    fixture: LongContext
    handle_classes: HandleClassRegistry = field(default_factory=HandleClassRegistry)
    snapshots: int = 0
    message_reads: list[MessageId] = field(default_factory=list)
    batches: list[tuple[MessageId, ...]] = field(default_factory=list)

    def require_owner(self, context_id: ContextId) -> None:
        if context_id != self.fixture.state.record.context_id:
            raise LookupError("Unknown Context")

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        self.require_owner(context_id)
        self.snapshots += 1
        return self.fixture.state

    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        self.require_owner(context_id)
        self.snapshots += 1
        return self.fixture.state.current_view()

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message:
        self.require_owner(context_id)
        self.message_reads.append(message_id)
        return self.fixture.log[message_id]

    async def messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_ids: tuple[MessageId, ...],
    ) -> Mapping[MessageId, PositionedMessage]:
        self.require_owner(context_id)
        self.batches.append(message_ids)
        positions = {
            identity: index for index, identity in enumerate(self.fixture.log, 1)
        }
        return {
            identity: (
                LogPosition(positions[identity]),
                SchemaVersion(1),
                self.fixture.log[identity],
            )
            for identity in message_ids
            if identity in self.fixture.log
        }

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        raise AssertionError("A scoped Run list does not read the directory")

    async def applications(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        run_id: RunId | None = None,
    ) -> tuple[DashboardContextApplicationView, ...]:
        raise AssertionError("A Run list does not read application assets")

    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[PostedCommunicationMessage, ...]:
        raise AssertionError("A Run list does not read interactions")

    async def resource(
        self, call: BoundaryCallContext, context_id: ContextId, resource_id: ResourceId
    ) -> ResourceRecord:
        raise AssertionError("A Run list does not read resource bodies")

    async def handle_contracts(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> HandleContractReadPort:
        return DeclaredHandleContracts(self.handle_classes)

    async def memory_root(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> str | None:
        return "shared/memory"


@dataclass
class LongContextObservabilityReads:
    fixture: LongContext
    snapshots: int = 0
    prompts: list[MessageId] = field(default_factory=list)
    diagnostic_reads: int = 0
    records: tuple[RuntimeDiagnosticRecord, ...] = ()
    coverage: ContextChangeCoverage = field(default_factory=ContextChangeCoverage)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        if context_id != self.fixture.state.record.context_id:
            raise LookupError("Unknown Context")
        self.snapshots += 1
        return self.fixture.state

    async def read_snapshot(
        self, context_id: ContextId, after: ContextChangeCursor | None
    ) -> ContextReadSnapshot:
        return self.coverage.capture(await self.snapshot(context_id), after)

    async def recorded_prompt(
        self, *, context_id: ContextId, operation: OperationRecord, state: ContextState
    ) -> AgentPromptSnapshot | None:
        if context_id != operation.context_id:
            raise LookupError("Wrong prompt owner")
        self.prompts.append(operation.request_message_id)
        if not isinstance(operation.origin, StepOperationOrigin):
            raise ValueError("A recorded decision requires its actual Step origin")
        return assemble_recorded_prompt(
            operation.origin.step_id,
            state,
        )

    def model_identity(self, model_id: str) -> tuple[str, str]:
        return ("openai", "gpt-recorded") if model_id == MODEL_ID else ("", model_id)

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        measured = StoreBytesView(bytes=0, sampled_at="2026-10-23T00:00:00Z")
        return measured, measured, 1

    async def system_stats(self) -> RuntimeStatsView:
        raise AssertionError("A Context query does not request system statistics")

    async def usage(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> UsageView:
        raise AssertionError("Summary derives canonical usage")

    async def attention(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[AttentionGroupView, ...]:
        raise AssertionError("Summary does not request attention")

    async def traces(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[TraceSummary, ...]:
        raise AssertionError("Summary does not request traces")

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        raise AssertionError("Summary does not request a trace")

    async def run_spans(
        self, *, context_id: ContextId, run_id: RunId
    ) -> tuple[SpanRecord, ...]:
        return ()

    async def diagnostics(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        self.diagnostic_reads += 1
        return tuple(
            record
            for record in self.records
            if record.context_id == context_id and record.run_id == run_id
        )

    async def run_diagnostics(
        self, *, context_id: ContextId, run_ids: tuple[RunId, ...]
    ) -> Mapping[RunId, tuple[RuntimeDiagnosticRecord, ...]]:
        self.diagnostic_reads += 1
        return {
            run_id: tuple(
                record
                for record in self.records
                if (record.context_id, record.run_id) == (context_id, run_id)
            )
            for run_id in run_ids
        }
