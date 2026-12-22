"""Bind each Run's inference to its selected Plugin provider registrations."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.provider import LLMMessage, ModelCompletion, ProviderError
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_submission import (
    CodeSubmissionReader,
    CodeSubmissionWriter,
)
from perdura.app.code_tool_loop import CodeRunStateAccess
from perdura.app.context_maintenance import request_maintenance
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.inference_prompt_record import record_inference_prompt
from perdura.infra.runtime.execution.code_inference import RegistryCodeInference
from perdura.infra.runtime.execution.step_decision_provider import (
    LiveStepInputProvider,
    RegistryStepLlm,
    inference_request_failed,
)
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.infra.telemetry.otel import CompletionCaptureConfig
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.code_run_definitions import (
    continuation_progress_limited,
    continued_inference,
    inference_reply_input,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunSettlement,
    ContextInferenceOrigin,
)
from perdura.kernel.context.context_sections import BUDGET_REASON_PREFIX
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.context_state_elements import WorkspaceReading
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.handle_state_refresh import handles_as_now
from perdura.kernel.execution.inference_prompt import (
    ChangedSource,
    InferenceFacts,
    render_inference_prompt,
)
from perdura.kernel.execution.profile_config import SystemRuntimeConfig
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.maintenance_round import (
    is_idle_maintenance,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from returns.result import Failure, Result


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
    writer: CodeSubmissionWriter
    clock: Callable[[], OccurredAt]
    admission_deadline: Callable[[], LocalDeadline]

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
        await record_inference_prompt(
            self.writer,
            context_id=run.invocation.context_id,
            run_id=run.invocation.run_id,
            model_id=model_id,
            messages=messages,
            secret_values=self.secret_values(),
            requested_at=self.clock(),
            deadline=self.admission_deadline(),
        )
        return await service.complete(
            messages,
            deadline=deadline,
            stream_idle_timeout_seconds=self.inference().retry.stream_idle_timeout_seconds,
            model_name=model_id,
            # Its diagnostics name no Run: a Run's own are the model requests
            # it waits on, and nothing waits on its name.
            context_id=run.invocation.context_id,
        )


class GatherInferenceFacts(Protocol):
    """Read what one inference needs from outside its Context's sections."""

    async def __call__(
        self,
        state: ContextState,
        run: RunRecord,
        input_message_id: MessageId,
        *,
        anchor: MessageId | None,
        maintenance: bool,
        now: OccurredAt,
    ) -> InferenceFacts: ...


# Characters per token when a request's size is judged before it is sent.
_CHARS_PER_TOKEN = 3


def _budget_chars(configured: SystemRuntimeConfig, model_id: str) -> int:
    """The characters one request may hold under the model's context budget."""

    model = configured.models.get(model_id)
    window = 128_000 if model is None else model.context_window
    factor = min(
        configured.context_budget_measured_factor,
        configured.context_budget_estimated_factor,
    )
    return int(window * factor * _CHARS_PER_TOKEN)


@dataclass(frozen=True)
class ContextCodeInferenceExecutor:
    """Resolve the configured Provider and complete an admitted native inference."""

    configurations: ContextRuntimeQueries
    inference: Callable[[], SystemRuntimeConfig]
    secret_values: Callable[[], Mapping[str, str]]
    diagnostics: RuntimeDiagnosticSink
    capture: CompletionCaptureConfig
    writer: CodeSubmissionWriter
    reader: CodeSubmissionReader
    clock: Callable[[], OccurredAt]
    admission_deadline: Callable[[], LocalDeadline]
    execution: StepExecutionConfig
    workspace_routes: Callable[[ContextId], Awaitable[tuple[WorkspaceReading, ...]]]
    changed_sources: Callable[[ContextState], Awaitable[tuple[ChangedSource, ...]]]
    facts: GatherInferenceFacts
    state_access: CodeRunStateAccess | None = None

    async def __call__(
        self, state: ContextState, run: RunRecord, origin: ContextInferenceOrigin
    ) -> None:
        admission = state.code_runs.inference_admission(origin.operation_id)
        if admission is None:
            # Stores written before native admission facts can hold queued work.
            # Their exact historical authority is recovered by the same Run.
            model_id = run.effective_model_id
            configuration = run.configuration
            goal_revision = state.code_runs.goal_revision.value
            communication_origin = state.original_invocation(run).communication_origin
        else:
            if admission.origin != origin:
                raise ValueError("Inference dispatch requires its exact admitted input")
            if admission.goal_revision != state.code_runs.goal_revision.value:
                raise ValueError("Inference admission belongs to a superseded goal")
            model_id = admission.model_id
            configuration = state.inference_configuration(
                admission.configuration_ref.sha256
            )
            goal_revision = admission.goal_revision
            communication_origin = admission.communication_origin
            # Shared prompt and policy readers still take the historical Run
            # lifecycle record. Its configuration and authority come from the
            # admission, never from an updated lifecycle projection.
            run = run.model_copy(
                update={
                    "configuration": configuration,
                    "request_flags": admission.request_flags,
                    "permission_goal_epoch": admission.permission_goal_epoch,
                }
            )
        if model_id is None:
            raise ValueError("Context inference has no selected model")
        configured = self.inference()
        registry = self.configurations.runtime_for(configuration).registry
        adapter = RegistryCodeInference(
            registry=LLMRegistry(
                config_reader=self.inference,
                provider_registry=registry.provider_registry,
                secret_values_reader=self.secret_values,
                diagnostic_sink=self.diagnostics,
                capture=self.capture,
            ),
            context_id=state.record.context_id,
            chain=contribution_owner_chain(
                context_lineage=tuple(item.context_id for item in configuration.lineage)
            ),
            writer=self.writer,
            reader=self.reader,
            clock=self.clock,
            secret_values=self.secret_values,
            retry=configured.retry,
            state_access=self.state_access,
        )
        maintenance = is_idle_maintenance(run.invocation)
        continued = continued_inference(state, origin.input_message_id)
        if maintenance:
            anchor = None
        elif continued is not None:
            anchor = continued.conversation_reply_to
        elif communication_origin is not None:
            # Only the owner's Dashboard and a parent handoff anchor the code
            # this inference submits; any other message is an input like the rest.
            anchor = (
                origin.input_message_id
                if inference_reply_input(state, origin.input_message_id) is not None
                else None
            )
        elif (
            state.is_opening_input(origin.input_message_id)
            or state.inbox.frame(origin.input_message_id).meta.name != CODE_RUN_SETTLED
        ):
            anchor = None
        else:
            settlement = CodeRunSettlement.model_validate(
                state.inbox.frame(origin.input_message_id).payload
            )
            if settlement.claim.goal_revision != goal_revision:
                raise ValueError("Code outcome belongs to a superseded goal")
            anchor = settlement.conversation_reply_to
        workspaces = (
            await self.workspace_routes(state.record.context_id)
            if state.record.layer is AgentRole.PERSONAL and not maintenance
            else ()
        )
        now = self.clock()
        observed = state.code_runs.namespace_view
        rendered = render_inference_prompt(
            state,
            run,
            origin,
            conversation_anchor=anchor,
            maintenance=maintenance,
            workspaces=workspaces,
            now=now,
            budget_chars=_budget_chars(configured, model_id),
            changed_sources=await self.changed_sources(state) if maintenance else (),
            facts=await self.facts(
                state,
                run,
                # A continued inference still works on the input it began with.
                origin.input_message_id
                if continued is None
                else continued.input_message_id,
                anchor=anchor,
                maintenance=maintenance,
                now=now,
            ),
            namespace=None
            if observed is None
            else await handles_as_now(
                observed.observed(),
                state,
                handle_classes=registry.handle_classes,
                messages=self.reader,
                observed_at=now,
                holding_run_id=run.invocation.run_id,
            ),
        )
        if rendered.omitted and state.context_sections.wants_budget_request():
            await request_maintenance(
                self.writer,
                context_id=state.record.context_id,
                request_id=MessageId(
                    derive_intent_digest(
                        "context.maintenance.budget", str(origin.operation_id)
                    )
                ),
                reason=(
                    f"{BUDGET_REASON_PREFIX}: {len(rendered.omitted)} tail entries "
                    "did not fit"
                ),
                occurred_at=self.clock(),
                deadline=self.admission_deadline(),
            )
        result = await adapter.complete(
            model_id=model_id,
            snapshot=rendered.snapshot,
            inference_id=origin.operation_id,
            goal_revision=goal_revision,
            deadline=lambda: create_local_deadline(
                self.execution.decision_phase_timeout_seconds
            ),
            admission_deadline=self.admission_deadline,
            conversation_anchor=anchor,
            inference_origin=origin,
            maintenance=maintenance,
            budget_chars=_budget_chars(configured, model_id),
            progress_limit=self.execution.max_steps_without_progress,
            continues=continued is not None,
            progress_limited=continued is not None
            and continuation_progress_limited(
                state,
                continued,
                progress_limit=self.execution.max_steps_without_progress,
            ),
            progress_reminder=run.configuration.settings.progress_reminder,
        )
        if isinstance(result, Failure):
            raise inference_request_failed(result.failure(), model_id=model_id)
