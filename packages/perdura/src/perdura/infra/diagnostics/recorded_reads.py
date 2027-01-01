"""Recorded diagnostic reads without execution residency or capability probes."""

import sqlite3
from collections.abc import Callable, Mapping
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
    require_context_metadata_owner,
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
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticFileReader
from perdura.infra.telemetry.span_file import SpanFileReader
from perdura.infra.telemetry.usage_file import (
    OutsideCalls,
    read_outside_calls,
    resolve_usage_file_path,
)
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    inference_public_id,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import addressed_inference
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.message_log import MessageLogError
from perdura.primitive.identities import ContextId, InferenceAddress


@dataclass(frozen=True)
class RecordedObservabilityReads:
    instance_root: Path
    instance: InstanceRows
    span_reader: SpanFileReader | None
    diagnostic_store: RuntimeDiagnosticFileReader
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

    def require_available(self, context_id: ContextId) -> None:
        """Nothing runs these Contexts here, so none is known to have failed."""

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        entry = ready_context_entry(self.instance.contexts, context_id)

        def asked(rows: ContextRows) -> AnswerT:
            require_context_metadata_owner(rows.context, entry)
            return question(rows)

        try:
            return await to_thread.run_sync(
                SqliteDiagnosticsMessageLogReader(
                    context_store_path(self.instance_root, context_id)
                ).read,
                asked,
            )
        except (OSError, sqlite3.Error, MessageLogError, ValueError) as error:
            raise ContextRuntimeUnavailableError(context_id) from error

    async def inference_origin(
        self, context_id: ContextId, inference_id: InferenceAddress
    ) -> ContextInferenceOrigin | None:
        """Which Inference this address names, if the Context holds it."""

        named = await self.read(
            context_id, partial(addressed_inference, address=inference_id)
        )
        return None if named is None else named.origin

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

    async def model_prices(self) -> ModelPrices:
        return ModelPrices(project_configured_model_prices(self.instance.settings))

    async def outside_calls(self) -> tuple[OutsideCalls, ...]:
        return await to_thread.run_sync(
            read_outside_calls, resolve_usage_file_path(self.instance_root)
        )

    async def usage(
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> UsageView:
        if context_id is not None and inference_id is not None:
            if await self.inference_origin(context_id, inference_id) is None:
                raise ValueError(f"Inference is absent: {inference_id}")
        return await build_usage_view(
            self,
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
            origin = await self.inference_origin(context_id, inference_id)
            if origin is not None:
                inference_id = inference_public_id(origin)
                if origin.run_id is not None:
                    aliases = (InferenceAddress(str(origin.operation_id)),)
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
                self.diagnostic_store.list_records,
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
                self.diagnostic_store,
                context_id,
                inference_ids,
                native_inferences,
            )
        )
