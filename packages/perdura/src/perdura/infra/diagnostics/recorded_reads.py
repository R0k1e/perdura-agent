"""Recorded diagnostic reads without execution residency or capability probes."""

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from anyio import to_thread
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
from perdura.infra.diagnostics.attention import build_attention_view
from perdura.infra.diagnostics.inference_usage import build_usage_view
from perdura.infra.diagnostics.message_log_access import (
    SqliteDiagnosticsMessageLogReader,
)
from perdura.infra.diagnostics.observability_query import (
    diagnostic_records_for_executions,
)
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.infra.telemetry.span_file import SpanFileReader
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.message_log import MessageLogError
from perdura.primitive.identities import ContextId, InferenceAddress, RunId


@dataclass(frozen=True)
class RecordedObservabilityReads:
    instance_root: Path
    instance: InstanceState
    span_reader: SpanFileReader | None
    diagnostic_store: SQLiteRuntimeDiagnosticStore | None
    store_usage: StoreUsageReader
    # The running Host run, when one holds the Instance; Host-level
    # diagnostics another Host run recorded are not this one's to handle.
    host_runtime_id: str | None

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
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> UsageView:
        if context_id is not None and inference_id is not None:
            state = await self.snapshot(context_id)
            if state.code_runs.inference_for_public_id(inference_id) is None:
                run_by_id(state, RunId(str(inference_id)))
        return await build_usage_view(
            self,
            self.model_identity,
            resolve_price=project_configured_model_prices(self.instance.settings).get,
            context_id=context_id,
            inference_id=inference_id,
        )

    async def attention(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[AttentionGroupView, ...]:
        return await build_attention_view(
            self,
            diagnostics=await self.diagnostics(
                context_id=context_id, inference_id=inference_id
            ),
            limit=limit,
            host_runtime_id=self.host_runtime_id,
            context_id=context_id,
            inference_id=inference_id,
        )

    async def traces(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[TraceSummary, ...]:
        aliases: tuple[InferenceAddress, ...] = ()
        if context_id is not None and inference_id is not None:
            state = await self.snapshot(context_id)
            inference_id = state.code_runs.canonical_inference_address(inference_id)
            admission = state.code_runs.inference_for_public_id(inference_id)
            if admission is not None:
                direct = InferenceAddress(str(admission.origin.operation_id))
                if direct != inference_id:
                    state.code_runs.canonical_inference_address(direct)
                    aliases = (direct,)
        return (
            ()
            if self.span_reader is None
            else tuple(
                await self.span_reader.list_recent_traces(
                    limit,
                    context_id=context_id,
                    inference_id=inference_id,
                    inference_aliases=aliases,
                )
            )
        )

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        return (
            ()
            if self.span_reader is None
            else tuple(await self.span_reader.get_trace_spans(trace_id))
        )

    async def diagnostics(
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        if self.diagnostic_store is None:
            return ()
        if context_id is not None and inference_id is not None:
            state = await self.snapshot(context_id)
            inference_id = state.code_runs.canonical_inference_address(inference_id)
            admission = state.code_runs.inference_for_public_id(inference_id)
            if admission is not None:
                return (
                    await self.inference_diagnostics(
                        context_id=context_id,
                        inference_ids=(inference_id,),
                        native_inferences=(admission.origin,),
                    )
                ).get(inference_id, ())
        return await to_thread.run_sync(
            partial(
                self.diagnostic_store.list_records,
                context_id=context_id,
                run_id=None if inference_id is None else RunId(str(inference_id)),
            )
        )

    async def inference_diagnostics(
        self,
        *,
        context_id: ContextId,
        inference_ids: tuple[InferenceAddress, ...],
        native_inferences: tuple[ContextInferenceOrigin, ...] = (),
    ) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
        if self.diagnostic_store is None:
            return {}
        return await to_thread.run_sync(
            partial(
                diagnostic_records_for_executions,
                self.diagnostic_store,
                context_id,
                inference_ids,
                native_inferences,
            )
        )
