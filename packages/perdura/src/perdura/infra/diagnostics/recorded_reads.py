"""Recorded diagnostic reads without execution residency or capability probes."""

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from anyio import to_thread
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.observability import (
    AttentionGroupView,
    RuntimeStatsView,
    SpanRecord,
    StoreBytesView,
    TraceSummary,
    UsageView,
)
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.config.derive import (
    project_configured_model_prices,
    project_model_settings_view,
)
from perdura.app.context_actor_access import (
    ContextRuntimeUnavailableError,
    ready_context_entry,
    require_context_store_owner,
)
from perdura.app.recorded_prompt_reader import recorded_prompt_snapshot
from perdura.infra.diagnostics.attention import build_attention_view
from perdura.infra.diagnostics.inference_usage import build_usage_view
from perdura.infra.diagnostics.message_log_access import (
    SqliteDiagnosticsMessageLogReader,
)
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.infra.telemetry.trace_store import KernelTraceStore
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.change_coverage import (
    ContextChangeCoverage,
    ContextChangeCursor,
    ContextReadSnapshot,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.messaging.message_log import MessageLogError
from perdura.primitive.identities import ContextId, RunId


@dataclass(frozen=True)
class RecordedObservabilityReads:
    instance_root: Path
    instance: InstanceState
    trace_store: KernelTraceStore | None
    diagnostic_store: SQLiteRuntimeDiagnosticStore | None
    store_usage: StoreUsageReader
    # The running Host run, when one holds the Instance; Host-level
    # diagnostics another Host run recorded are not this one's to handle.
    host_runtime_id: str | None
    coverage: ContextChangeCoverage = field(default_factory=ContextChangeCoverage)

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(
            entry.intent.context_id
            for entry in self.instance.contexts.entries
            if entry.phase is ContextProvisioningPhase.READY
        )

    async def snapshot(self, context_id: ContextId) -> ContextState:
        entry = ready_context_entry(self.instance.contexts, context_id)
        try:
            state = await to_thread.run_sync(
                SqliteDiagnosticsMessageLogReader(
                    context_store_path(self.instance_root, context_id)
                ).read_state
            )
            require_context_store_owner(state, entry)
        except (OSError, sqlite3.Error, MessageLogError, ValueError) as error:
            raise ContextRuntimeUnavailableError(context_id) from error
        return state

    async def read_snapshot(
        self, context_id: ContextId, after: ContextChangeCursor | None
    ) -> ContextReadSnapshot:
        return self.coverage.capture(await self.snapshot(context_id), after)

    async def recorded_prompt(
        self, *, context_id: ContextId, operation: OperationRecord, state: ContextState
    ) -> AgentPromptSnapshot | None:
        return await recorded_prompt_snapshot(
            self, context_id, operation, captured_state=state
        )

    def model_identity(self, model_id: str) -> tuple[str, str]:
        model = next(
            (
                item
                for item in project_model_settings_view(self.instance.settings).models
                if str(item.model_id) == model_id
            ),
            None,
        )
        return ("", model_id) if model is None else (model.protocol, model.model_name)

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        return await self.store_usage.context(context_id)

    async def system_stats(self) -> RuntimeStatsView:
        raise ValueError("Live system diagnostics require a resident Host")

    async def usage(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> UsageView:
        if context_id is not None and run_id is not None:
            (await self.snapshot(context_id)).run(run_id)
        return await build_usage_view(
            self,
            self.model_identity,
            resolve_price=project_configured_model_prices(self.instance.settings).get,
            unstable_prefix_limit=20,
            context_id=context_id,
            run_id=run_id,
        )

    async def attention(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[AttentionGroupView, ...]:
        return await build_attention_view(
            self,
            diagnostics=await self.diagnostics(context_id=context_id, run_id=run_id),
            limit=limit,
            host_runtime_id=self.host_runtime_id,
            context_id=context_id,
            run_id=run_id,
        )

    async def traces(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[TraceSummary, ...]:
        return (
            ()
            if self.trace_store is None
            else tuple(
                await self.trace_store.list_recent_traces(
                    limit,
                    context_id=context_id,
                    run_id=run_id,
                )
            )
        )

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        return (
            ()
            if self.trace_store is None
            else tuple(await self.trace_store.get_trace_spans(trace_id))
        )

    async def run_spans(
        self, *, context_id: ContextId, run_id: RunId
    ) -> tuple[SpanRecord, ...]:
        return (
            ()
            if self.trace_store is None
            else tuple(
                await self.trace_store.list_run_spans(
                    context_id=context_id,
                    run_id=run_id,
                )
            )
        )

    async def diagnostics(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        if self.diagnostic_store is None:
            return ()
        return await to_thread.run_sync(
            partial(
                self.diagnostic_store.list_records,
                context_id=context_id,
                run_id=run_id,
            )
        )

    async def run_diagnostics(
        self, *, context_id: ContextId, run_ids: tuple[RunId, ...]
    ) -> Mapping[RunId, tuple[RuntimeDiagnosticRecord, ...]]:
        if self.diagnostic_store is None:
            return {}
        return await to_thread.run_sync(
            partial(self.diagnostic_store.list_run_records, context_id, run_ids)
        )
