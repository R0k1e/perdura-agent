"""Bind each Run's inference to its selected Plugin provider registrations."""

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import operation_outcome_certainty
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.provider import LLMMessage, ModelCompletion, ProviderError
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_submission import (
    CodeSubmissionReader,
    CodeSubmissionWriter,
)
from perdura.app.code_tool_loop import CodeRunStateAccess
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.runtime.execution.step_decision_provider import (
    LiveStepInputProvider,
    RegistryCodeInference,
    RegistryStepLlm,
)
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.infra.telemetry.otel import CompletionCaptureConfig
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.code_run_definitions import (
    inference_reply_input,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    CodeRunSettlement,
    ContextInferenceOrigin,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.maintenance_history import prepare_maintenance_history
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.profile_config import SystemRuntimeConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.maintenance_round import (
    MAINTENANCE_HISTORY_LIMIT,
    MaintainedContextHistory,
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


def _inbox_input(state: ContextState, message_id: MessageId) -> dict[str, object]:
    """One Inbox frame as the model reads it: its kind and committed body."""

    frame = state.inbox.frame(message_id)
    return {
        "kind": str(frame.meta.name),
        "message_id": str(message_id),
        "body": frame.payload,
    }


def native_inference_prompt(
    state: ContextState,
    run: RunRecord,
    origin: ContextInferenceOrigin,
    *,
    history_limit: int,
    conversation_anchor: MessageId | None = None,
    maintenance_input: MaintainedContextHistory | None = None,
    workspaces: tuple[dict[str, str], ...] = (),
) -> AgentPromptSnapshot:
    """Assemble the Context-owned input and visible Dashboard history."""
    owner = state.record.context_id
    original = (
        inference_reply_input(state, conversation_anchor)
        if conversation_anchor is not None
        else inference_reply_input(state, origin.input_message_id)
    )
    channel = operator_channel_id(owner) if original is None else original.channel_id
    context_endpoint = context_endpoint_id(owner)
    requester = (
        dashboard_endpoint_id(owner)
        if original is None
        else original.sender_endpoint_id
    )
    before_input = run.invocation.communication_origin is None
    maintained = state.maintained_history
    messages = state.communication.messages
    first_visible = 0
    through = None if maintained is None else maintained.through(channel)
    if through is not None:
        for index, message in enumerate(messages):
            if not before_input and message.message_id == origin.input_message_id:
                break
            if message.message_id == through:
                first_visible = index + 1
                break
    history: list[dict[str, str]] = []
    for index in (
        range(len(messages) - 1, first_visible - 1, -1)
        if maintenance_input is None
        else ()
    ):
        message = messages[index]
        if len(history) >= history_limit:
            break
        if message.message_id == origin.input_message_id:
            before_input = True
            continue
        if (
            not before_input
            or message.channel_id != channel
            or not isinstance(message.content, TextMessageContent)
        ):
            continue
        if message.sender_endpoint_id == context_endpoint:
            role = "assistant"
        elif message.sender_endpoint_id == requester:
            role = "user"
        else:
            continue
        history.append({"role": role, "text": message.content.text})
    if maintenance_input is not None:
        current = {
            "maintenance": maintenance_input.entries
            if maintenance_input.edit is None
            else maintenance_input.edit.model_dump(mode="json")
        }
    elif run.invocation.communication_origin is not None:
        if original is not None and isinstance(original.content, TextMessageContent):
            current = {
                "user_message": original.content.text,
                "message_id": str(original.message_id),
                "channel_id": str(original.channel_id),
            }
        else:
            current = {"message": _inbox_input(state, origin.input_message_id)}
    elif state.is_opening_input(origin.input_message_id):
        # The Context was just opened: its goal, already above, is the input.
        current = {"opening": {"message_id": str(origin.input_message_id)}}
    elif (
        state.inbox.frame(origin.input_message_id).meta.name == CONTEXT_METADATA_CHANGED
    ):
        revised = ContextMetadataChanged.model_validate(
            state.inbox.frame(origin.input_message_id).payload
        )
        current = {
            "goal_revision": {
                "previous_goal": revised.previous_goal,
                "goal": revised.goal,
            }
        }
    else:
        frame = state.inbox.frame(origin.input_message_id)
        settlement = (
            CodeRunSettlement.model_validate(frame.payload)
            if frame.meta.name == CODE_RUN_SETTLED
            else None
        )
        if settlement is None:
            # A handle result, a child's result, a cross-Agent message: one
            # typed input, shown as it was committed.
            current = {"input": _inbox_input(state, origin.input_message_id)}
        elif settlement.decision is not None:
            current = {"code_decision": settlement.decision.model_dump(mode="json")}
        else:
            current = {
                "code_outcome": settlement.model_dump(
                    mode="json",
                    include={
                        "outcome",
                        "detail",
                        "value_excerpt",
                        "stdout_tail",
                        "stderr_tail",
                        "traceback",
                        "stopped_at",
                    },
                    exclude_defaults=True,
                )
            }
            if settlement.outcome in {
                CodeRunOutcome.FAILED,
                CodeRunOutcome.INTERRUPTED,
            }:
                current["recent_operations"] = [
                    {
                        "name": operation.request.name,
                        "operation_id": operation.operation_id,
                        "terminal_message_id": operation.terminal_message_id,
                        "certainty": operation_outcome_certainty(
                            operation.phase, operation.outcome
                        ),
                        "outcome": operation.outcome,
                    }
                    for operation in state.operations.recent_of_code_run(
                        settlement.claim.claim_id, limit=16
                    )
                ]
    # Keep the committed revision ahead of the changing conversation and mailbox
    # so new inputs do not invalidate its provider prompt prefix.
    maintained_prefix: tuple[AgentDataPlaneSection, ...] = ()
    if maintained is not None and first_visible:
        edit = maintained.edit
        if edit is not None:
            maintained_prefix = (
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Maintained standing context",
                    body=json.dumps(
                        [
                            entry.model_dump(mode="json")
                            for entry in edit.standing_context
                            if entry.channel_id is None or entry.channel_id == channel
                        ],
                        ensure_ascii=False,
                    ),
                    placement=SectionPlacement.DEFINITION,
                ),
            )
        maintained_prefix += (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT,
                title="Maintained conversation history",
                body=json.dumps(
                    maintained.entries
                    if edit is None
                    else [
                        entry.model_dump(mode="json")
                        for entry in (
                            tuple(
                                entry
                                for entry in edit.history
                                if entry.channel_id is None
                                or entry.channel_id == channel
                            )[-MAINTENANCE_HISTORY_LIMIT:]
                        )
                    ],
                    ensure_ascii=False,
                ),
                placement=SectionPlacement.DEFINITION,
            ),
        )
    return AgentPromptSnapshot(
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=(
            "You are the agent responsible for this Context. Answer in the user's language. "
            "Your own text is private: nobody else reads it. To speak to anyone, "
            "send from code: from perdura.abi.tool.communication_message import "
            "send_to_channel, then await send_to_channel(channel_id, text, "
            "reply_to=message_id). Use the code tool to run Python work. A submission receipt confirms admission only; report a result "
            "only after it is available. Where download is available, use "
            "path = await web.download_file(url). Use await web.download(url) for "
            "a cancellable transfer Handle. "
            "Use await work.create(goal, done_when=...) "
            "to create a WorkItem, await item.start() before acting, and "
            "await item.complete() when its condition is met. To wait for an existing WorkItem, import "
            "WorkItemHandle from perdura.plugins.builtin.work.tools.work_handle, "
            "construct it with its context_id and work_item_id, and await it. "
            "For a durable timer, call await events.subscribe with "
            "events.source.timer.every(seconds, max_fires=...) and "
            "events.action.code(program, arguments={...}). The program receives "
            "args['input'] and args['event']. Use await me.context.history(limit=20) for "
            "read-only execution history in this Context. Pass next_before as before to read older entries, or pass step_seq for an exact legacy Step."
            " When args contains input_message_id, a CodeRun can await a direct follow-up. Import CommunicationMessageHandle "
            "from perdura.abi.tool.communication_message. Await "
            "CommunicationMessageHandle(message_id=args['input_message_id']) to read the reply text."
            + (
                " For Maintenance, edit args['standing_context'] and args['history'], then return args."
                " Each list entry has id, text, sources and an optional channel_id. Move, edit, add or delete entries."
                " History is one editable page. Retained entries outside this page stay unchanged and become editable in later revisions."
                " Use a unique string ID for a new entry. Sources must be original message IDs from the entry's frozen channel."
                if maintenance_input is not None
                else ""
            )
            + (
                " Delegate to an existing Workspace using its AgentHandle: message = await workspace.send(instruction)."
                " If tracking is needed, await message. When the Workspace creates a WorkItem for that request, the receipt contains "
                "work_item. Use WorkItemHandle(**receipt['work_item']) and await it for completion."
                " Use a context_id from the workspace list. The workspace replies on the original conversation."
                if state.record.layer is AgentRole.PERSONAL
                and maintenance_input is None
                else ""
            )
        ),
        context_prefix=ContextPrefix(sections=maintained_prefix),
        current_state=None,
        retained_turns=(),
        definition_change_pending=False,
        current_mailbox_content=json.dumps(
            {
                "goal": state.record.goal,
                "conversation": list(reversed(history)),
                **({"workspaces": workspaces} if workspaces else {}),
                "work_items": [
                    {
                        "context_id": str(item.context_id),
                        "work_item_id": str(item.work_item_id),
                        "goal": item.goal,
                        "phase": item.phase.value,
                    }
                    for item in state.work.open_items(owner)
                ],
                **current,
            },
            ensure_ascii=False,
        ),
        observation_is_call_result=False,
        current_step_index=None,
        current_inbox_message_ids=(origin.input_message_id,),
        timezone_policy=TimezonePolicy(
            user_timezone=run.configuration.settings.user_timezone
        ),
        current_visible_messages=None,
        window_policy=None,
        namespace_observation=None,
        dashboard_assembly=None,
    )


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
    workspace_routes: Callable[[ContextId], Awaitable[tuple[dict[str, str], ...]]]
    state_access: CodeRunStateAccess | None = None

    async def __call__(
        self, state: ContextState, run: RunRecord, origin: ContextInferenceOrigin
    ) -> None:
        model_id = run.effective_model_id
        if model_id is None:
            raise ValueError("Context inference has no selected model")
        configured = self.inference()
        registry = self.configurations.runtime_for(run.configuration).registry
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
                context_lineage=tuple(
                    item.context_id for item in run.configuration.lineage
                )
            ),
            writer=self.writer,
            reader=self.reader,
            clock=self.clock,
            retry=configured.retry,
            state_access=self.state_access,
        )
        goal_revision = state.code_runs.goal_revision.value
        maintenance_input = (
            prepare_maintenance_history(state)
            if is_idle_maintenance(run.invocation)
            else None
        )
        if maintenance_input is not None:
            anchor = None
        elif run.invocation.communication_origin is not None:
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
            if state.record.layer is AgentRole.PERSONAL and maintenance_input is None
            else ()
        )
        result = await adapter.complete(
            model_id=model_id,
            snapshot=native_inference_prompt(
                state,
                run,
                origin,
                history_limit=configured.code_context_keep_steps,
                conversation_anchor=anchor,
                maintenance_input=maintenance_input,
                workspaces=workspaces,
            ),
            inference_id=origin.operation_id,
            goal_revision=goal_revision,
            deadline=lambda: create_local_deadline(
                self.execution.decision_phase_timeout_seconds
            ),
            admission_deadline=self.admission_deadline,
            conversation_anchor=anchor,
            inference_origin=origin,
            maintenance_input=maintenance_input,
        )
        if isinstance(result, Failure):
            raise ValueError(f"Context inference failed: {result.failure().code}")
