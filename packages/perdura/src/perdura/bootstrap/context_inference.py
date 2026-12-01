"""Bind each Run's inference to its selected Plugin provider registrations."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.provider import LLMMessage, ModelCompletion, ProviderError
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.runtime.execution.step_decision_provider import (
    LiveStepInputProvider,
    RegistryStepLlm,
)
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.infra.telemetry.otel import CompletionCaptureConfig
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.profile_config import SystemRuntimeConfig
from perdura.kernel.run.models import RunRecord
from returns.result import Result


@dataclass(frozen=True)
class ContextStepInputProviderFactory:
    configurations: ContextRuntimeQueries
    inference: Callable[[], SystemRuntimeConfig]
    secret_values: Callable[[], Mapping[str, str]]
    diagnostics: RuntimeDiagnosticSink
    capture: CompletionCaptureConfig

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> LiveStepInputProvider:
        del instance_root
        invocation = activation.run.invocation
        if (filesystem.context_id, filesystem.run_id) != (
            invocation.context_id,
            invocation.run_id,
        ):
            raise ValueError("Inference filesystem belongs to another Run")
        registry = self.configurations.runtime_for(
            activation.run.configuration
        ).registry
        return LiveStepInputProvider(
            llm=RegistryStepLlm(
                LLMRegistry(
                    config_reader=self.inference,
                    provider_registry=registry.provider_registry,
                    secret_values_reader=self.secret_values,
                    diagnostic_sink=self.diagnostics,
                    capture=self.capture,
                ),
                context_id=invocation.context_id,
                run_id=invocation.run_id,
                chain=contribution_owner_chain(
                    context_lineage=tuple(
                        item.context_id for item in activation.run.configuration.lineage
                    )
                ),
                retry=self.inference().retry,
            )
        )


@dataclass(frozen=True)
class RunNamingInference:
    """One tool-less completion through a Run's own provider registrations.

    The naming of a Run uses its frozen driver and configuration, the same
    owner chain its Steps use, and no tool: it is not a Step and records no
    model.infer operation.
    """

    configurations: ContextRuntimeQueries
    inference: Callable[[], SystemRuntimeConfig]
    secret_values: Callable[[], Mapping[str, str]]
    diagnostics: RuntimeDiagnosticSink
    capture: CompletionCaptureConfig

    async def complete(
        self,
        run: RunRecord,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, ProviderError]:
        model_id = run.effective_model_id
        if model_id is None:
            raise ValueError("A Run without a model cannot be named")
        registry = self.configurations.runtime_for(run.configuration).registry
        service = LLMRegistry(
            config_reader=self.inference,
            provider_registry=registry.provider_registry,
            secret_values_reader=self.secret_values,
            diagnostic_sink=self.diagnostics,
            capture=self.capture,
        ).get(
            model_id,
            chain=contribution_owner_chain(
                context_lineage=tuple(
                    item.context_id for item in run.configuration.lineage
                )
            ),
        )
        return await service.complete(
            messages,
            deadline=deadline,
            stream_idle_timeout_seconds=self.inference().retry.stream_idle_timeout_seconds,
            model_name=model_id,
            context_id=run.invocation.context_id,
            run_id=run.invocation.run_id,
        )
