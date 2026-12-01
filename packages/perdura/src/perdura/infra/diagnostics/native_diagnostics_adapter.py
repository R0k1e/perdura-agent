"""Native diagnostic read adapter over canonical runtime authorities."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.observability import (
    AttentionGroupView,
    RuntimeStatsView,
    SpanRecord,
    StoreBytesView,
    TraceSummary,
    UsageView,
)
from perdura.abi.plugin.provider import ProviderCapabilityResolver
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.recorded_prompt_reader import (
    RecordedPromptReadPort,
    recorded_prompt_snapshot,
)
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.infra.diagnostics.attention import ContextOpenedAt, build_attention_view
from perdura.infra.diagnostics.inference_usage import (
    ContextHistoryPort,
    build_usage_view,
)
from perdura.infra.diagnostics.observability_query import ObservabilityReadPort
from perdura.infra.diagnostics.runtime_stats import build_runtime_stats_view
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.runtime.config.model_price import read_configured_model_prices
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.infra.telemetry.startup import StartupTrace
from perdura.infra.telemetry.trace_store import KernelTraceStore
from perdura.kernel.context.change_coverage import (
    ContextChangeCursor,
    ContextReadSnapshot,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.primitive.identities import ContextId, RunId


class ObservabilityRuntime(
    ContextHistoryPort, RecordedPromptReadPort, InstanceSettingsRuntime, Protocol
):
    """Reads from the same Instance and Context actors."""

    async def read_snapshot(
        self, context_id: ContextId, after: ContextChangeCursor | None
    ) -> ContextReadSnapshot: ...


@dataclass(frozen=True)
class LocalObservabilityReadAdapter(ObservabilityReadPort):
    """Compose existing read authorities without adding aggregate storage."""

    runtime: ObservabilityRuntime
    settings: SettingsUseCases
    process_boundary: ResolvedProcessBoundary
    trace_store: KernelTraceStore | None
    runtime_diagnostic_store: SQLiteRuntimeDiagnosticStore
    store_usage: StoreUsageReader
    startup: StartupTrace
    host_runtime_id: str
    context_opened_at: ContextOpenedAt
    resolve_capability: ProviderCapabilityResolver = lambda _provider: None

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.runtime.snapshot(context_id)

    async def read_snapshot(
        self, context_id: ContextId, after: ContextChangeCursor | None
    ) -> ContextReadSnapshot:
        return await self.runtime.read_snapshot(context_id, after)

    async def recorded_prompt(
        self,
        *,
        context_id: ContextId,
        operation: OperationRecord,
        state: ContextState,
    ) -> AgentPromptSnapshot | None:
        return await recorded_prompt_snapshot(
            self.runtime, context_id, operation, captured_state=state
        )

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        return await self.store_usage.context(context_id)

    def model_identity(self, model_id: str) -> tuple[str, str]:
        models = {
            str(model.model_id): model
            for model in self.settings.read_instance_models(self.runtime).models
        }
        model = models.get(model_id)
        if model is None:
            return "", model_id
        return model.protocol, model.model_name

    async def system_stats(self) -> RuntimeStatsView:
        return await build_runtime_stats_view(
            self.runtime,
            self.process_boundary,
            await self.store_usage.runtime(),
            self.startup.snapshot(),
        )

    async def usage(
        self,
        *,
        context_id: ContextId | None,
        run_id: RunId | None,
    ) -> UsageView:
        prices = await to_thread.run_sync(
            read_configured_model_prices,
            self.runtime.state.settings,
            self.resolve_capability,
        )
        return await build_usage_view(
            self.runtime,
            self.model_identity,
            resolve_price=prices.by_id.get,
            subscriptions=prices.subscriptions,
            unstable_prefix_limit=20,
            context_id=context_id,
            run_id=run_id,
        )

    async def attention(
        self,
        *,
        context_id: ContextId | None,
        run_id: RunId | None,
        limit: int,
    ) -> tuple[AttentionGroupView, ...]:
        return await build_attention_view(
            self.runtime,
            diagnostics=await self.diagnostics(context_id=context_id, run_id=run_id),
            limit=limit,
            host_runtime_id=self.host_runtime_id,
            context_opened_at=self.context_opened_at,
            context_id=context_id,
            run_id=run_id,
        )

    async def traces(
        self,
        *,
        context_id: ContextId | None,
        run_id: RunId | None,
        limit: int,
    ) -> tuple[TraceSummary, ...]:
        store = self.trace_store
        if store is None:
            return ()
        return tuple(
            await store.list_recent_traces(
                limit,
                context_id=context_id,
                run_id=run_id,
            )
        )

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        store = self.trace_store
        if store is None:
            return ()
        return tuple(await store.get_trace_spans(trace_id))

    async def run_spans(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
    ) -> tuple[SpanRecord, ...]:
        store = self.trace_store
        if store is None:
            return ()
        return tuple(await store.list_run_spans(context_id=context_id, run_id=run_id))

    async def diagnostics(
        self,
        *,
        context_id: ContextId | None,
        run_id: RunId | None,
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        return await to_thread.run_sync(
            partial(
                self.runtime_diagnostic_store.list_records,
                context_id=context_id,
                run_id=run_id,
            )
        )

    async def run_diagnostics(
        self,
        *,
        context_id: ContextId,
        run_ids: tuple[RunId, ...],
    ) -> Mapping[RunId, tuple[RuntimeDiagnosticRecord, ...]]:
        return await to_thread.run_sync(
            partial(
                self.runtime_diagnostic_store.list_run_records,
                context_id,
                run_ids,
            )
        )


__all__ = ["LocalObservabilityReadAdapter"]
