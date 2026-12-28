"""Bind each Run's inference to its selected Plugin provider registrations."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import NamedTuple, Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.permission import PermissionDeniedError
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.selected_model import (
    SelectedProviderModelMetadata,
    selected_model_service_object,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_submission import (
    CodeSubmissionReader,
    CodeSubmissionWriter,
)
from perdura.app.code_tool_loop import CodeRunReads
from perdura.app.code_windows import CodeWindows
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.open_model_requests import OpenModelRequests
from perdura.infra.runtime.execution.code_inference import RegistryCodeInference
from perdura.infra.runtime.execution.model_request import (
    inference_request_failed,
)
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.infra.telemetry.otel import CompletionCaptureConfig
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.infra.update_surface import resolve_product_version
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.authorization import require_not_forbidden
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    InferenceAdmission,
    InferenceContextFull,
    InferenceExecution,
    InferencePhase,
    NamespaceView,
)
from perdura.kernel.context.commands import PromptOutdated
from perdura.kernel.context.context_sections import PromptChange, PromptRoom
from perdura.kernel.context.inference_commands import (
    continued_inference,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import INFERENCE, INPUT, NAMESPACE_VIEW, latest
from perdura.kernel.context.section_rows import sections_head
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.execution.current_state_rows import WorkspaceReading
from perdura.kernel.execution.handle_state_refresh import handles_as_now
from perdura.kernel.execution.inference_prompt import (
    ChangedSource,
    InferenceFacts,
    render_inference_prompt,
)
from perdura.kernel.execution.profile_config import SystemRuntimeConfig
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.inbox.claims import goal_revision, is_opening_input
from perdura.kernel.inbox.said_rows import inference_reply_input
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.failure import InferenceRequestFailed
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId
from returns.result import Failure


class InferenceReader(CodeSubmissionReader, ContextReads, Protocol):
    """What an Inference reads of its Context: its Messages and its rows."""


class GatherInferenceFacts(Protocol):
    """Read what one inference needs from outside its Context's sections."""

    async def __call__(
        self,
        context_id: ContextId,
        inference: InferenceExecution,
        input_message_id: MessageId,
        *,
        anchor: MessageId | None,
        maintenance: bool,
        now: OccurredAt,
    ) -> InferenceFacts: ...

    def skill_update(
        self,
        inference: InferenceExecution,
        previous: tuple[ExecutionSkillPin, ...],
        current: tuple[ExecutionSkillPin, ...],
    ) -> tuple[PromptChange, ...]: ...


class InferenceContexts(CodeRunReads, Protocol):
    async def now(self, context_id: ContextId) -> ContextNow: ...


class _InferenceInput(NamedTuple):
    """What the rows say of the input one admitted inference took."""

    anchor: MessageId | None
    # A continued inference still works on the input it began with.
    work_input: MessageId
    continues: bool
    progress_limited: bool
    namespace: NamespaceView | None


def _inference_input(
    rows: RowReader, *, admission: InferenceAdmission
) -> _InferenceInput:
    origin = admission.origin
    current = rows.get(INFERENCE, str(origin.operation_id))
    if (
        current is None
        or current.origin != origin
        or current.lifecycle is None
        or current.lifecycle.phase is not InferencePhase.QUEUED
    ):
        raise ValueError("Inference dispatch requires its exact admitted input")
    if admission.goal_revision != goal_revision(rows):
        raise ValueError("Inference admission belongs to a superseded goal")
    continued = continued_inference(rows, origin.input_message_id)
    return _InferenceInput(
        anchor=None
        if admission.maintenance
        else _conversation_anchor(rows, admission, continued),
        work_input=origin.input_message_id
        if continued is None
        else continued.input_message_id,
        continues=continued is not None,
        progress_limited=continued is not None and continued.progress_limited,
        namespace=latest(rows, NAMESPACE_VIEW),
    )


def _conversation_anchor(
    rows: RowReader,
    admission: InferenceAdmission,
    continued: InferenceContextFull | None,
) -> MessageId | None:
    """The person's or the parent's message that this inference's code answers."""

    taken = admission.origin.input_message_id
    if continued is not None:
        return continued.conversation_reply_to
    if admission.communication_origin is not None:
        # Any other message is an input like the rest.
        return None if inference_reply_input(rows, taken) is None else taken
    if is_opening_input(rows, taken):
        return None
    entry = rows.get(INPUT, str(taken))
    if entry is None:
        raise ValueError(f"Inbox input does not exist; message_id={taken!r}")
    if entry.name != CODE_RUN_SETTLED:
        return None
    settlement = settlement_of(rows, entry.body)
    if settlement.claim.goal_revision != admission.goal_revision:
        raise ValueError("Code outcome belongs to a superseded goal")
    return settlement.conversation_reply_to


# Characters per token when a request's size is judged before it is sent.
_CHARS_PER_TOKEN = 3


def _prompt_room(
    rows: RowReader, *, configured: SystemRuntimeConfig, model_id: str
) -> PromptRoom:
    head = sections_head(rows)
    model = configured.models[model_id]
    answer_limit = model.reply_limit(configured.runtime.execution.max_output_tokens)
    measured = head.chars_per_token.get(model_id)
    ratio = _CHARS_PER_TOKEN if measured is None else measured
    factor = (
        configured.context_budget_estimated_factor
        if measured is None
        else configured.context_budget_measured_factor
    )
    input_limit = int((model.context_window - answer_limit) * ratio)
    budget = min(int(model.context_window * factor * ratio), input_limit)
    if head.half_budget is not None and head.input_limit is not None:
        budget = min(budget, head.half_budget * 2)
        input_limit = min(input_limit, head.input_limit)
    return PromptRoom(budget=budget, input_limit=input_limit)


@dataclass(frozen=True)
class ContextCodeInferenceExecutor:
    """Resolve the configured Provider and complete an admitted native inference."""

    configurations: ContextRuntimeQueries
    inference: Callable[[], SystemRuntimeConfig]
    secret_values: Callable[[], Mapping[str, str]]
    model_metadata: Callable[[str], SelectedProviderModelMetadata | None]
    diagnostics: RuntimeDiagnosticSink
    capture: CompletionCaptureConfig
    writer: CodeSubmissionWriter
    reader: InferenceReader
    clock: Callable[[], OccurredAt]
    admission_deadline: Callable[[], LocalDeadline]
    execution: ExecutionConfig
    workspace_routes: Callable[[ContextId], Awaitable[tuple[WorkspaceReading, ...]]]
    changed_sources: Callable[[ContextNow], Awaitable[tuple[ChangedSource, ...]]]
    facts: GatherInferenceFacts
    contexts: InferenceContexts
    take_what_waits: Callable[[ContextId, OperationId], Awaitable[bool]]
    code_windows: CodeWindows = field(default_factory=CodeWindows)
    open_requests: OpenModelRequests = field(default_factory=OpenModelRequests)

    def _require_model(self, context_id: ContextId, model_id: str) -> None:
        """Refuse a request to a model that a stored rule names.

        A rule for all objects speaks of what the Agent's work reaches, so it
        does not take away the model the Agent thinks with.
        """

        model = self.model_metadata(model_id)
        if model is None:
            return
        key = model.api_key_binding
        try:
            require_not_forbidden(
                self.configurations.resident_lineage(context_id),
                selected_model_service_object(LOCAL_INSTANCE_ID, model),
                *(
                    ()
                    if key is None
                    else (secret_binding_object(LOCAL_INSTANCE_ID, key),)
                ),
                by_name=True,
            )
        except PermissionDeniedError as error:
            reason = f"The model {model_id} cannot be used. {error.refusal}"
            raise InferenceRequestFailed(
                f"Context inference failed: {reason}",
                agent_sentence=reason,
                model_failure=None,
            ) from error

    async def __call__(
        self, context_id: ContextId, execution: InferenceExecution
    ) -> None:
        admission = execution.admission
        origin = admission.origin
        committed = await self.contexts.now(context_id)
        asked = await self.contexts.read(
            context_id,
            partial(
                _inference_input,
                admission=admission,
            ),
        )
        model_id = admission.model_id
        configuration = execution.configuration
        goal_revision = admission.goal_revision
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
            context_id=context_id,
            chain=contribution_owner_chain(
                context_lineage=tuple(item.context_id for item in configuration.lineage)
            ),
            writer=self.writer,
            reader=self.reader,
            clock=self.clock,
            secret_values=self.secret_values,
            retry=configured.retry,
            state_access=self.contexts,
            code_windows=self.code_windows,
            open_requests=self.open_requests,
            require_model=partial(self._require_model, context_id),
            skill_update=partial(self.facts.skill_update, execution),
        )
        maintenance = admission.maintenance
        anchor = asked.anchor
        workspaces = (
            await self.workspace_routes(context_id)
            if committed.record.layer is AgentRole.PERSONAL and not maintenance
            else ()
        )
        now = self.clock()
        initial = InferenceExecution(
            admission.model_copy(update={"current_execution_skills": None}),
            configuration,
        )
        room_for = partial(_prompt_room, configured=configured, model_id=model_id)
        room = await self.contexts.read(context_id, room_for)
        facts = await self.facts(
            context_id,
            initial,
            asked.work_input,
            anchor=anchor,
            maintenance=maintenance,
            now=now,
        )
        shown = partial(
            render_inference_prompt,
            execution=initial,
            origin=origin,
            conversation_anchor=anchor,
            maintenance=maintenance,
            workspaces=workspaces,
            now=now,
            budget_chars=room.budget,
            window_chars=room.input_limit,
            observation_window=configured.observation_window,
            observation_window_ceiling=configured.observation_window_ceiling,
            program=resolve_product_version(),
            changed_sources=await self.changed_sources(committed)
            if maintenance
            else (),
            facts=facts,
            namespace=None
            if asked.namespace is None
            else await handles_as_now(
                asked.namespace.observed(),
                self.contexts,
                context_id,
                handle_classes=registry.handle_classes,
                messages=self.reader,
                observed_at=now,
                holding_run_id=origin.run_id,
            ),
        )
        while True:
            rendered = await self.contexts.read(context_id, shown)
            if await self.take_what_waits(context_id, origin.operation_id):
                # The prompt may show what the Inference had not taken yet.
                await self(
                    context_id,
                    await self.configurations.inference_execution(
                        context_id, origin.operation_id
                    ),
                )
                return
            try:
                result = await adapter.complete(
                    model_id=model_id,
                    snapshot=rendered.snapshot,
                    facts=facts,
                    input_ids=tuple(
                        dict.fromkeys(
                            (asked.work_input, *admission.additional_input_ids)
                        )
                    ),
                    sending=rendered.sending,
                    steps_left=rendered.steps_left,
                    inference_id=origin.operation_id,
                    goal_revision=goal_revision,
                    deadline=LocalDeadline.idle_only
                    if configured.models[model_id].stream
                    else partial(
                        create_local_deadline,
                        self.execution.decision_phase_timeout_seconds,
                    ),
                    admission_deadline=self.admission_deadline,
                    conversation_anchor=anchor,
                    inference_origin=origin,
                    maintenance=maintenance,
                    room=room,
                    room_for=room_for,
                    progress_limit=self.execution.max_code_runs_without_progress,
                    continues=asked.continues,
                    skill_pins=admission.execution_skills,
                    progress_limited=asked.progress_limited,
                    progress_reminder=configuration.settings.progress_reminder,
                )
            except PromptOutdated:
                continue
            break
        if isinstance(result, Failure):
            raise inference_request_failed(result.failure(), model_id=model_id)
