from __future__ import annotations

import pytest
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.context_execution import read_responsible
from helpers.historical_step_commands import (
    RunOpeningFacts,
    StartRun,
    StartStep,
    opening_brief_message_ids,
)
from helpers.long_context_history import long_context
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageDefinitionNotFoundError,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    WakeAlways,
)
from perdura.abi.plugin.provider import CostBasis, ModelCompletion, UsageMetrics
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    PluginToolResultPresentation,
    build_plugin_tool_result_definition,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.app.recorded_step_decision import recorded_step_input_from_operation
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import MediaMessageContent, MessageContentKind
from perdura.kernel.communication.transform import (
    CommunicationMessagePresentation,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    context_changed_message_definition,
)
from perdura.kernel.context.change_transform import (
    ContextChangedPresentation,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.run.commands import RecordStepExit, RunContinue, RunReturn
from perdura.kernel.run.messages import STEP_EXIT_RECORDED
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    ResourceId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict


class _CanonicalPromptPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    private_trace: str


class _ProjectedPromptPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


class _SinglePromptPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        payload = message.data
        if not isinstance(payload, _CanonicalPromptPayload):
            raise ValueError("prompt transform requires its canonical payload")
        return AgentVisibleMessageProjection(
            data=_ProjectedPromptPayload(text=payload.text)
        )


def _prompt_projection_definition(
    transform: _SinglePromptPresentation,
) -> MessageDefinition:
    def reduce(state: BaseModel, message: Message) -> BaseModel:
        del message
        return state

    return MessageDefinition(
        name=parse_message_name("runtime.prompt_fact"),
        scope=MessageScope.CONTEXT,
        payload=_CanonicalPromptPayload,
        schema_version=SchemaVersion(1),
        reducer=reduce,
    )


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={"name": "Prompt run", "goal": "Prompt invocation goal"}
            ),
            "driver": LlmDriverSpec(
                model_id="provider/model", description="Prompt behavior"
            ),
        }
    )


def test_prompt_boundary_rejects_duplicate_message_transform_owner() -> None:
    registry = MessageDefinitionRegistry()
    registry.register(_prompt_projection_definition(_SinglePromptPresentation()))
    registry.register(_prompt_projection_definition(_SinglePromptPresentation()))

    with pytest.raises(DefinitionRegistryError, match="duplicate Message"):
        registry.close()


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-015 / -014: single-writer and agent-visible projection
# ---------------------------------------------------------------------------


def _keep_state(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _hidden_definition() -> MessageDefinition:
    return MessageDefinition(
        name=parse_message_name("runtime.hidden_fact"),
        scope=MessageScope.CONTEXT,
        payload=_CanonicalPromptPayload,
        schema_version=SchemaVersion(1),
        reducer=_keep_state,
    )


def _change_registry(*, hidden: bool = False) -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.register(context_changed_message_definition(_keep_state))
    registry.register_presentation(
        CONTEXT_CHANGED,
        MessagePresentation(projector=ContextChangedPresentation()),
        owner="test",
        visibility=MessageVisibility(
            audience=ContextBroadcastAudience(), wake=WakeAlways()
        ),
    )
    if hidden:
        registry.register(_hidden_definition())
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return effective


def _plugin_tool_result_message(
    message_id: str,
    *,
    plugin: str,
    tool_name: str,
    failed: bool,
) -> Message:
    payload = PluginToolResultPayload(
        operation_id=OperationId(f"op-{message_id}"),
        tool_name=tool_name,
        result=None if failed else SyscallResult(value={"ok": True}),
        error=(
            SyscallError(
                category=SyscallErrorCategory.VALIDATION,
                code=SyscallErrorCode("rejected"),
                developer=DeveloperDiagnostic(summary="the call was rejected"),
                agent_sentence="the call was rejected",
                details=None,
            )
            if failed
            else None
        ),
    )
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name(f"plugin.{plugin}.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:plugin"),
            ),
            at=OccurredAt(3.0),
        ),
        data=payload,
    )


def test_media_message_attachment_path_survives_message_projection() -> None:
    message = Message(
        meta=MessageMeta(
            id=MessageId("media-1"),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:media"),
            ),
            at=OccurredAt(4.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=EndpointId("context:long-context"),
            content=MediaMessageContent(
                kind=MessageContentKind.MEDIA,
                caption="scan of page 2",
                media_type="image/png",
            ),
            attachments=(
                ResourceAttachment(
                    resource_id=ResourceId("resource-media-1"),
                    name="page-2.png",
                ),
            ),
        ),
    )
    transform = CommunicationMessagePresentation()
    view = AgentViewContext()
    visible = transform(message, view)

    projected = visible.data
    assert projected["content"] == {
        "kind": "media",
        "caption": "scan of page 2",
        "media_type": "image/png",
    }
    assert projected["attachments"] == [
        {
            "name": "page-2.png",
            "path": "attachments/resource-media-1/page-2.png",
        }
    ]


def test_unknown_or_invalid_message_payloads_fail_before_projection() -> None:
    registry = _change_registry()
    with pytest.raises(MessageDefinitionNotFoundError, match="definition not found"):
        registry.resolve(parse_message_name("work.invented"), SchemaVersion(1))
    with pytest.raises(ValueError):
        registry.validate_payload(
            CONTEXT_CHANGED,
            SchemaVersion(1),
            _CanonicalPromptPayload(text="x", private_trace="y"),
        )
    foreign = _plugin_tool_result_message(
        "foreign",
        plugin="other",
        tool_name="shell.exec",
        failed=False,
    )
    transform = PluginToolResultPresentation(name=PluginName("acme"))
    with pytest.raises(ValueError, match="another Plugin Message"):
        transform(foreign, AgentViewContext())


def test_most_specific_message_name_ownership_is_deterministic() -> None:
    plugin_definition = build_plugin_tool_result_definition(
        PluginName("acme"), scope=MessageScope.CONTEXT
    )
    registry = MessageDefinitionRegistry()
    registry.register(plugin_definition)
    registry.register(
        MessageDefinition(
            name=parse_message_name("plugin.acme.note"),
            scope=MessageScope.CONTEXT,
            payload=_CanonicalPromptPayload,
            schema_version=SchemaVersion(1),
            reducer=_keep_state,
        )
    )
    registry.close()
    resolved = registry.resolve(
        parse_message_name("plugin.acme.tool_result"),
        SchemaVersion(1),
    )
    assert resolved is plugin_definition
    assert (
        registry.resolve(
            parse_message_name("plugin.acme.tool_result"), SchemaVersion(1)
        )
        is plugin_definition
    )
    assert not registry.has_presentation(parse_message_name("plugin.acme.note"))

    duplicate = MessageDefinitionRegistry()
    duplicate.register(
        build_plugin_tool_result_definition(
            PluginName("acme"), scope=MessageScope.CONTEXT
        )
    )
    duplicate.register(
        build_plugin_tool_result_definition(
            PluginName("acme"), scope=MessageScope.CONTEXT
        )
    )
    with pytest.raises(DefinitionRegistryError, match="duplicate Message"):
        duplicate.close()


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-003: completion, decision, and recorded inference evidence
# ---------------------------------------------------------------------------


def _apply_run_command(
    state: ContextState, data: BaseModel
) -> tuple[ContextState, tuple[Message, ...]]:
    definition = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.input_model is type(data)
    )
    assert definition.authorizer(data, state)
    messages = definition.decision(data, state)
    definitions = {item.name: item for item in context_message_definitions()}
    for message in messages:
        reduced = definitions[message.meta.name].reducer(state, message)
        assert isinstance(reduced, ContextState)
        state = reduced
    return state, messages


def _active_run_state() -> ContextState:
    fixture = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    record = fixture.record.model_copy(
        update={
            "layer": AgentRole.WORKSPACE,
        }
    )
    state = ContextState(
        record=record,
        communication=fixture.communication,
    )
    state = admit_run(
        state,
        _run().invocation,
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:prompt"),
    )
    run_id = _run().invocation.run_id
    state, _ = _apply_run_command(
        state,
        StartRun(
            context_id=record.context_id,
            run_id=run_id,
            message_id=MessageId("run-started"),
            occurred_at=OccurredAt(2),
            source=source,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId("prompt-start")
            ),
        ),
    )
    state, _ = _apply_run_command(
        state,
        StartStep(
            context_id=record.context_id,
            run_id=run_id,
            step_id=StepId("step-0"),
            seq=StepSeq(0),
            attempt=AttemptOrdinal(1),
            inbox_message_ids=(),
            message_id=MessageId("step-started"),
            occurred_at=OccurredAt(3),
            source=source,
        ),
    )
    return state


def _record_step_exit(*, succeed: bool) -> tuple[ContextState, tuple[Message, ...]]:
    state = _active_run_state()
    run = state.runs[0]
    output = StepOutput(value=python_value_ref("succeeded-output") if succeed else None)
    command = RecordStepExit(
        context_id=state.record.context_id,
        run_id=run.invocation.run_id,
        step_id=StepId("step-0"),
        attempt=run.attempt,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=output, error=None
        ),
        transition=RunReturn(value=python_value_ref("succeeded-output"))
        if succeed
        else RunContinue(),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            runtime_context=runtime_context(
                context_id=state.record.context_id,
                run_id=run.invocation.run_id,
                step_id=StepId("step-0"),
            ),
            canonical_code="result = 1\n",
            execution_result=output,
            text_output=StepTextOutput(),
        ),
        message_id=MessageId("step-completed"),
        occurred_at=OccurredAt(4),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:prompt"),
        ),
    )
    return _apply_run_command(state, command)


def test_executed_code_alone_is_not_completion_but_a_python_return_is() -> None:
    continued, continued_messages = _record_step_exit(succeed=False)
    assert continued.runs[0].phase is RunPhase.RUNNING
    assert any(
        message.meta.name == STEP_EXIT_RECORDED for message in continued_messages
    )
    assert continued.step(StepId("step-0")).execution is not None
    finished, finished_messages = _record_step_exit(succeed=True)
    assert finished.runs[0].phase is RunPhase.SUCCEEDED
    terminal = finished.step(StepId("step-0")).terminal
    assert terminal is not None and terminal.output is not None
    assert terminal.output.value == python_value_ref("succeeded-output")
    assert any(message.meta.name == STEP_EXIT_RECORDED for message in finished_messages)


def _succeeded_infer_operation(completion: ModelCompletion) -> OperationRecord:
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId("op-infer"),
        context_id=_run().invocation.context_id,
        run_id=_run().invocation.run_id,
        origin=StepOperationOrigin(step_id=StepId("step-0")),
        request=SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={"driver": "llm"},
        ),
        request_message_id=MessageId("infer-requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=OccurredAt(2.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("infer-succeeded"),
        terminal_at=OccurredAt(3.0),
        result=SyscallResult(
            value=completion.model_dump(mode="json"),
        ),
    )


def test_recorded_inference_evidence_preserves_usage_and_cache_metadata() -> None:
    completion = ModelCompletion(
        content="answer",
        usage=UsageMetrics(
            input_tokens=120,
            cached_input_tokens=90,
            output_tokens=8,
            total_tokens=128,
            total_cost=0.5,
            cost_basis=CostBasis.PRICE_TABLE,
        ),
        finish_reason="stop",
    )
    recorded = recorded_step_input_from_operation(
        _succeeded_infer_operation(completion)
    )

    assert isinstance(recorded, ModelCompletion)
    assert recorded.usage.input_tokens == 120
    assert recorded.usage.cached_input_tokens == 90
    assert recorded.usage.uncached_input_tokens == 30
    assert recorded.usage.cache_hit_rate == 0.75
    assert recorded.content == "answer"
