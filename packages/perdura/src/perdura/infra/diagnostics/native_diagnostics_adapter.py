"""Native diagnostic read adapter over canonical runtime authorities."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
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
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.infra.diagnostics.attention import (
    AttentionReadPort,
    ContextOpenedAt,
    build_attention_view,
)
from perdura.infra.diagnostics.inference_usage import build_usage_view
from perdura.infra.diagnostics.observability_query import (
    ObservabilityReadPort,
    diagnostic_records_for_executions,
)
from perdura.infra.diagnostics.runtime_stats import build_runtime_stats_view
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.runtime.config.model_price import read_configured_model_prices
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticFileReader
from perdura.infra.telemetry.span_file import SpanFileReader
from perdura.infra.telemetry.startup import StartupTrace
from perdura.infra.telemetry.usage_file import OutsideCalls, read_outside_calls
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    inference_public_id,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import addressed_inference
from perdura.kernel.execution.usage import ModelPrices
from perdura.primitive.identities import ContextId, InferenceAddress


class ObservabilityRuntime(AttentionReadPort, InstanceSettingsRuntime, Protocol):
    """Reads from the same Instance and Context actors."""


@dataclass(frozen=True)
class LocalObservabilityReadAdapter(ObservabilityReadPort):
    """Compose existing read authorities without adding aggregate storage."""

    runtime: ObservabilityRuntime
    settings: SettingsUseCases
    process_boundary: ResolvedProcessBoundary
    span_reader: SpanFileReader | None
    runtime_diagnostic_store: RuntimeDiagnosticFileReader
    store_usage: StoreUsageReader
    usage_path: Path
    startup: StartupTrace
    host_runtime_id: str
    context_opened_at: ContextOpenedAt
    resolve_capability: ProviderCapabilityResolver = lambda _provider: None

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.runtime.read(context_id, question)

    async def inference_origin(
        self, context_id: ContextId, inference_id: InferenceAddress
    ) -> ContextInferenceOrigin | None:
        """Which Inference this address names, if the Context holds it."""

        named = await self.read(
            context_id, partial(addressed_inference, address=inference_id)
        )
        return None if named is None else named.origin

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

    async def model_prices(self) -> ModelPrices:
        return await to_thread.run_sync(
            read_configured_model_prices,
            self.runtime.state.settings,
            self.resolve_capability,
        )

    async def outside_calls(self) -> tuple[OutsideCalls, ...]:
        return await to_thread.run_sync(read_outside_calls, self.usage_path)

    async def usage(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
    ) -> UsageView:
        return await build_usage_view(
            self.runtime,
            self.model_identity,
            prices=await self.model_prices(),
            outside=() if context_id is not None else await self.outside_calls(),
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
            self.runtime,
            diagnostics=await self.diagnostics(
                context_id=context_id, inference_id=inference_id
            ),
            limit=limit,
            host_runtime_id=self.host_runtime_id,
            context_opened_at=self.context_opened_at,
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
            origin = await self.inference_origin(context_id, inference_id)
            if origin is not None:
                inference_id = inference_public_id(origin)
                if origin.run_id is not None:
                    aliases = (InferenceAddress(str(origin.operation_id)),)
        store = self.span_reader
        if store is None:
            return ()
        return tuple(
            await store.list_recent_traces(
                limit,
                context_id=context_id,
                inference_id=inference_id,
                inference_aliases=aliases,
            )
        )

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        store = self.span_reader
        if store is None:
            return ()
        return tuple(await store.get_trace_spans(trace_id))

    async def diagnostics(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        if context_id is not None and inference_id is not None:
            origin = await self.inference_origin(context_id, inference_id)
            if origin is not None:
                shown = inference_public_id(origin)
                return (
                    await self.inference_diagnostics(
                        context_id=context_id,
                        inference_ids=(shown,),
                        native_inferences=(origin,),
                    )
                ).get(shown, ())
        return await to_thread.run_sync(
            partial(
                self.runtime_diagnostic_store.list_records,
                context_id=context_id,
                inference_id=inference_id,
            )
        )

    async def inference_diagnostics(
        self,
        *,
        context_id: ContextId,
        inference_ids: tuple[InferenceAddress, ...],
        native_inferences: tuple[ContextInferenceOrigin, ...] = (),
    ) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
        return await to_thread.run_sync(
            partial(
                diagnostic_records_for_executions,
                self.runtime_diagnostic_store,
                context_id,
                inference_ids,
                native_inferences,
            )
        )


__all__ = ["LocalObservabilityReadAdapter"]
