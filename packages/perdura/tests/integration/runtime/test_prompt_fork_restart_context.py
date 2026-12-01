"""Native frozen Step inputs, stored Prompt recovery and immutable namespace IO.

Actual ContextActor/SQLite commands and current-state reopen own persistence;
request-only matrices retain the real renderer and canonical record producer.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi import FastAPI
from helpers.actor_deadline import actor_test_deadline
from helpers.long_context_history import long_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.runtime_context import runtime_context
from httpx import ASGITransport, AsyncClient
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDefinition,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.api.http.dashboard.context_steps import router as context_steps_router
from perdura.api.http.deps import get_application_services
from perdura.app.context_step_queries import ContextStepQueries
from perdura.contracts.dashboard.steps import DashboardStepFullContextView
from perdura.infra.runtime.context_step_reads import LocalContextStepReads
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.kernel.agent.notice.agent_context_assembler import assemble_agent_context
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.commands import (
    ContextCommandRefused,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderRole,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_segments import StateSegmentForm
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_state import render_code_history
from perdura.kernel.execution.invocation_boundary import (
    InvocationBoundary,
    InvocationTrigger,
    InvocationTriggerKind,
)
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_transport import decode_generation
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL, PARSER_VERSION
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.commands import RecordStepExit, RunContinue, StartRun, StartStep
from perdura.kernel.run.definitions import RECORD_STEP_EXIT, START_RUN, START_STEP
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import STEP_STARTED, StepStarted
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.transcript import run_generation_turns
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

_CALLER_BOUNDARY = InvocationBoundary(
    trigger=InvocationTrigger(kind=InvocationTriggerKind.CALLER)
)
_OWNER = long_context(
    runs=1, steps_per_run=1, messages_per_run=0
).state.record.context_id
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:native-prompt"),
)


@dataclass(frozen=True)
class _StepServices:
    steps: ContextStepQueries


class _OperatorMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request.state.principal_id = "operator"
        return await call_next(request)


async def _no_memory_root(run: RunRecord) -> str | None:
    return None


async def _full_context(
    opened: NativeExternalRuns, context_id: ContextId, run_id: RunId, step_id: StepId
) -> DashboardStepFullContextView:
    services = _StepServices(
        ContextStepQueries(
            LocalContextStepReads(
                opened.reads,
                contexts=opened.contexts,
                configurations=opened.configurations,
                memory_root=_no_memory_root,
            )
        )
    )
    app = FastAPI()
    app.add_middleware(_OperatorMiddleware)
    app.include_router(context_steps_router)
    app.dependency_overrides[get_application_services] = lambda: services
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://backend"
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{context_id}/runs/{run_id}/steps/{step_id}/full-context",
            headers={"X-Request-ID": "prompt-recovery"},
        )
    assert response.status_code == 200, response.text
    return DashboardStepFullContextView.model_validate(response.json())


class _MailboxPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    text: str


def _run(*, description: str = "Prompt behavior") -> RunRecord:
    run = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.runs[-1]
    return run.model_copy(
        update={
            "driver": LlmDriverSpec(model_id="provider/model", description=description),
        }
    )


def _visible(message_id: str, text: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=parse_message_name("communication.message_posted"),
            source=_SOURCE,
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_MailboxPayload(text=text),
    )


def _data_plane(
    *,
    context_goal: str = "Ship the feature",
    context_id: ContextId = _OWNER,
    title: str = "Context",
) -> AgentDataPlane:
    return AgentDataPlane(
        context=AgentDataPlaneContext(context_id=context_id, goal=context_goal),
        skills=(),
        timezone_policy=TimezonePolicy(),
    )


def _namespace(
    handles: tuple[AgentDataPlaneHandleObservation, ...] = (),
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(), handles=handles, variables=(), variable_memory_total_bytes=0
    )


def _retained(snapshot: AgentPromptSnapshot, step_id: StepId) -> AgentGenerationTurn:
    assert snapshot.current_step_index is not None
    record = derive_step_prompt_record(snapshot, step_id=step_id)
    turn = record.turn
    return AgentGenerationTurn(
        step_id=step_id,
        step_index=snapshot.current_step_index,
        mailbox_content=turn.mailbox_content,
        mailbox_segments=turn.mailbox_segments,
        observations_content=turn.observations_content,
        observation_segments=turn.observation_segments,
        state=turn.state_segment,
        definition=recorded_definition_segment(snapshot),
        completion=None,
    )


def _jump_policy() -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy.for_recorded_window(
        RetainedTurnWindow.jumping(bound=0, ceiling=1, floor=1),
        replay_retained_calls=False,
    )


def _tool_capability(name: str, signature: str) -> AgentCapability:
    return AgentCapability(
        kind="primitive", name=name, description="Probe tool.", signature=signature
    )


def _context(
    *,
    messages: tuple[AgentVisibleMessage, ...],
    data_plane: AgentDataPlane | None = None,
    capabilities: tuple[AgentCapability, ...] = (),
) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",),
            capabilities=capabilities,
        ),
        data_plane=data_plane if data_plane is not None else _data_plane(),
        visible_messages=messages,
    )


def _window(observation_window: int = 10) -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=observation_window,
        code_context_keep_steps=1,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


@asynccontextmanager
async def _running(
    root: Path,
) -> AsyncIterator[tuple[NativeExternalRuns, ContextId, RunId]]:
    async with native_external_runs(root) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "native-prompt"},
            json={
                "goal": "Verify native prompt persistence",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                    "sandbox": "workspace-write",
                },
            },
        )
        assert response.status_code == 200, response.text
        context_id = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(context_id)
        state = await opened.contexts.snapshot(context_id)
        (execution,) = state.runs
        run_id = execution.invocation.run_id
        command_id = CommandId("prompt-run-start")
        await opened.commands.submit(
            context_id,
            Command(
                command_id=command_id,
                name=START_RUN,
                data=StartRun(
                    context_id=context_id,
                    run_id=run_id,
                    message_id=MessageId("run-started"),
                    occurred_at=OccurredAt(4),
                    source=_SOURCE,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(command_id),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        yield opened, context_id, run_id


async def _post(
    opened: NativeExternalRuns, context_id: ContextId, run_id: RunId, name: str
) -> None:
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"post:{name}"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=operator_channel_id(context_id),
                sender_endpoint_id=dashboard_endpoint_id(context_id),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=f"body:{name}"
                ),
                attachments=(),
                message_id=MessageId(name),
                occurred_at=OccurredAt(10),
                reply_to=None,
                origin=None,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    state = await opened.contexts.snapshot(context_id)
    assigned = next(
        item for item in state.conversation_inputs if item.message_id == MessageId(name)
    )
    assert assigned.assigned_run_id == run_id


async def _start_command(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    *,
    window: int = 10,
) -> Command:
    state = await opened.contexts.snapshot(context_id)
    run = state.run(run_id)
    index = state.next_step_seq()
    lane = pending_lane_from(
        opened.contexts.artifacts_for(context_id).message_definitions
    )
    return Command(
        command_id=CommandId(f"start-step:{index}"),
        name=START_STEP,
        data=StartStep(
            context_id=context_id,
            run_id=run_id,
            step_id=StepId(f"step-{index}"),
            seq=index,
            attempt=run.attempt,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, run, StepMode.NORMAL, lane
            ),
            wake_message_ids=next_step_wake_message_ids(
                state,
                run,
                lane,
                opened.contexts.artifacts_for(context_id).message_definitions,
            ),
            retained_turn_window=RetainedTurnWindow.bounded(window),
            message_id=MessageId(f"started:{index}"),
            occurred_at=OccurredAt(20 + int(index)),
            source=_SOURCE,
        ),
    )


async def _start(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    *,
    window: int = 10,
) -> Command:
    command = await _start_command(opened, context_id, run_id, window=window)
    await opened.commands.submit(context_id, command, deadline=actor_test_deadline())
    return command


async def _end(
    opened: NativeExternalRuns, context_id: ContextId, run_id: RunId
) -> None:
    state = await opened.contexts.snapshot(context_id)
    step = state.active_step(run_id)
    assert step is not None
    output = StepOutput(value=None)
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"end:{step.seq}"),
            name=RECORD_STEP_EXIT,
            data=RecordStepExit(
                context_id=context_id,
                run_id=run_id,
                step_id=step.step_id,
                attempt=step.attempt,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED, output=output, error=None
                ),
                transition=RunContinue(),
                execution=StepExecutionRecord(
                    execution_ms=0.0,
                    runtime_context=runtime_context(
                        context_id=context_id,
                        run_id=run_id,
                        step_id=step.step_id,
                        step_index=int(step.seq),
                    ),
                    canonical_code=f"value_{step.seq} = {step.seq}\n",
                    execution_result=output,
                    text_output=StepTextOutput(),
                ),
                message_id=MessageId(f"ended:{step.seq}"),
                occurred_at=OccurredAt(30 + int(step.seq)),
                source=_SOURCE,
            ),
        ),
        deadline=actor_test_deadline(),
    )


def _snapshot(
    opened: NativeExternalRuns,
    state: ContextState,
    run_id: RunId,
    step_id: StepId,
    *,
    window: int = 10,
) -> AgentPromptSnapshot:
    step, run = state.step(step_id), state.run(run_id)
    definitions = opened.contexts.artifacts_for(
        state.record.context_id
    ).message_definitions
    context = assemble_agent_context(
        AgentDefinition(base_instructions=("Follow the committed context.",)),
        _data_plane(
            context_id=state.record.context_id,
            title=state.record.title,
            context_goal=state.record.goal,
        ),
        tuple(
            state.inbox.frame(message_id).framed_message(definitions)
            for message_id in step.inbox_message_ids
        ),
        definitions,
        MessageGuideContributionRegistry(),
        AgentViewContext(
            endpoint_authorities=state.communication.endpoint_authority_bindings(),
            viewer_endpoint_id=run.responsible_endpoint_id,
        ),
    )
    turns = run_generation_turns(
        state,
        prior_steps=state.prior_history_steps(before_seq=step.seq),
        history=state.conversation.code_history,
    )
    retained = RetainedTurnWindow.bounded(window).retain(turns)
    if retained:
        floor = retained[0]
        recorded = state.step_prompts.get(floor.step_id)
        assert recorded is not None and recorded.definition_digest is not None
        front = state.prompt_definitions.get(recorded.definition_digest)
        assert front is not None
        turns = tuple(
            turn.model_copy(update={"definition": front})
            if turn.step_id == floor.step_id
            else turn
            for turn in turns
        )
    assert run.started_at is not None
    return render_agent_prompt(
        run_started_at=run.started_at,
        context=context,
        run=run,
        step_index=step.seq,
        prior_turns=turns,
        window_policy=_window(window),
        namespace=_namespace(),
    )


async def _record(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    step_id: StepId,
    snapshot: AgentPromptSnapshot,
) -> None:
    state = await opened.contexts.snapshot(context_id)
    driver = state.run(run_id).driver
    assert isinstance(driver, LlmDriverSpec)
    operation_id = OperationId(
        derive_operation_id(
            step_id=str(step_id), operation_ordinal=DECISION_OPERATION_ORDINAL
        )
    )
    definition = recorded_definition_segment(snapshot)
    assert definition is not None
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"decision:{step_id}"),
            name=RECORD_STEP_DECISION_REQUEST,
            data=RecordStepDecisionRequest(
                operation_id=operation_id,
                context_id=context_id,
                run_id=run_id,
                origin=StepOperationOrigin(step_id=step_id),
                request=SyscallRequest(
                    name=MODEL_INFER_SYSCALL,
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "driver": driver.model_dump(mode="json"),
                        "parser_version": PARSER_VERSION,
                    },
                ),
                retained_input_sha256=digest_retained_input(
                    snapshot.model_dump(mode="json")
                ),
                prompt=derive_step_prompt_record(snapshot, step_id=step_id),
                definition=definition.model_dump(mode="json"),
                message_id=MessageId(f"decision-requested:{step_id}"),
                occurred_at=OccurredAt(24),
                deadline_at=None,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"decision-start:{step_id}"),
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=MessageId(f"decision-started:{step_id}"),
                occurred_at=OccurredAt(25),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    completion = ModelCompletion(
        content=f"answer:{step_id}",
        usage=UsageMetrics(input_tokens=5, output_tokens=2, total_tokens=7),
        finish_reason="stop",
    )
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"decision-success:{step_id}"),
            name=RECORD_SYSCALL_SUCCESS,
            data=RecordSyscallSuccess(
                operation_id=operation_id,
                result=SyscallResult(value=completion.model_dump(mode="json")),
                message_id=MessageId(f"decision-succeeded:{step_id}"),
                occurred_at=OccurredAt(26),
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def test_next_step_freezes_eligible_unconsumed_inbox_identities_exactly_once(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as (opened, context_id, run_id):
        await _post(opened, context_id, run_id, "inbox-a")
        await _post(opened, context_id, run_id, "inbox-b")
        command = await _start(opened, context_id, run_id)
        assert isinstance(command.data, StartStep)
        assert (MessageId("inbox-a"), MessageId("inbox-b")) == tuple(
            item
            for item in command.data.inbox_message_ids
            if item in {MessageId("inbox-a"), MessageId("inbox-b")}
        )
        state = await opened.contexts.snapshot(context_id)
        step = state.step(command.data.step_id)
        assert step.inbox_message_ids == command.data.inbox_message_ids
        fact = await opened.contexts.message(context_id, command.data.message_id)
        assert fact.meta.name == STEP_STARTED
        assert isinstance(fact.data, StepStarted)
        assert fact.data.step == step


async def test_prompt_projects_only_frozen_inbox_and_later_messages_stay_eligible(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as (opened, context_id, run_id):
        await _post(opened, context_id, run_id, "frozen")
        first = await _start(opened, context_id, run_id)
        assert isinstance(first.data, StartStep)
        before = await opened.contexts.snapshot(context_id)
        snapshot = _snapshot(opened, before, run_id, first.data.step_id)
        await _record(opened, context_id, run_id, first.data.step_id, snapshot)
        await _post(opened, context_id, run_id, "committed-later")
        after = await opened.contexts.snapshot(context_id)
        assert (
            after.step(first.data.step_id).inbox_message_ids
            == before.step(first.data.step_id).inbox_message_ids
        )
        assert MessageId("committed-later") not in snapshot.current_inbox_message_ids
        await _end(opened, context_id, run_id)
        second = await _start(opened, context_id, run_id)
        assert isinstance(second.data, StartStep)
        later_state = await opened.contexts.snapshot(context_id)
        later = _snapshot(opened, later_state, run_id, second.data.step_id)
        assert MessageId("committed-later") in later.current_inbox_message_ids
        assert MessageId("frozen") not in later.current_inbox_message_ids
        assert "body:committed-later" in later.current_mailbox_content


async def test_recorded_prompt_snapshot_carries_complete_request_audit_evidence(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as (opened, context_id, run_id):
        await _post(opened, context_id, run_id, "first-user-mailbox")
        first = await _start(opened, context_id, run_id)
        assert isinstance(first.data, StartStep)
        state = await opened.contexts.snapshot(context_id)
        first_snapshot = _snapshot(opened, state, run_id, first.data.step_id)
        await _record(opened, context_id, run_id, first.data.step_id, first_snapshot)
        await _end(opened, context_id, run_id)
        await _post(opened, context_id, run_id, "latest-user-mailbox")
        second = await _start(opened, context_id, run_id)
        assert isinstance(second.data, StartStep)
        state = await opened.contexts.snapshot(context_id)
        snapshot = _snapshot(opened, state, run_id, second.data.step_id)
        await _record(opened, context_id, run_id, second.data.step_id, snapshot)
        assert len(snapshot.retained_turns) == 1
        assert any(
            item.role is AgentProviderRole.ASSISTANT
            for item in snapshot.provider_messages
        )
        assert "body:first-user-mailbox" in snapshot.provider_messages[1].content
        assert "body:latest-user-mailbox" in snapshot.current_mailbox_content
    async with native_external_runs(tmp_path, recover=True) as reopened:
        recovered = await reopened.contexts.snapshot(context_id)
        restored = assemble_recorded_prompt(second.data.step_id, recovered)
        assert restored is not None
        assert restored.provider_messages == snapshot.provider_messages
        assert restored.current_inbox_message_ids == snapshot.current_inbox_message_ids
        operation = recovered.operations.decision_of(second.data.step_id)
        assert operation is not None
        assert recovered.step_prompts.get(second.data.step_id) is not None


def test_committed_request_reflects_current_tool_surface_and_metadata() -> None:
    stale = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            messages=(_visible("m0", "one"),),
            capabilities=(_tool_capability("shell.exec", "shell.exec(command: str)"),),
        ),
        run=_run(description="Original description"),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    current = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            messages=(_visible("m1", "two"),),
            data_plane=_data_plane(context_goal="Revised goal"),
            capabilities=(
                _tool_capability("shell.exec", "shell.exec(command: str)"),
                _tool_capability("mcp.files.read", "mcp.files.read(path: str)"),
            ),
        ),
        run=_run(description="Revised description"),
        step_index=StepSeq(1),
        prior_turns=(_retained(stale, StepId("step-0")),),
        window_policy=_jump_policy(),
        namespace=_namespace(),
        invocation=_CALLER_BOUNDARY,
    )

    assert {capability.name for capability in current.capabilities} == {
        "shell.exec",
        "mcp.files.read",
    }
    assert "Revised goal" in current.data_plane_content

    fresh_context = _context(
        messages=(_visible("m1", "two"),),
        data_plane=_data_plane(context_goal="Revised goal"),
        capabilities=current.capabilities,
    )
    ordinary = render_agent_prompt(
        run_started_at=OccurredAt(100),
        context=fresh_context,
        run=_run(description="Revised description"),
        step_index=StepSeq(1),
        prior_turns=(_retained(stale, StepId("step-0")),),
        window_policy=_window(),
        namespace=_namespace(),
    )
    assert ordinary.static_prompt_content == stale.static_prompt_content
    assert ordinary.capabilities == stale.capabilities
    assert ordinary.definition_change_pending
    assert current.capabilities == fresh_context.definition.capabilities
    assert current.retained_turns == ()
    assert not current.definition_change_pending


def test_execution_display_metadata_keeps_the_context_goal_projection() -> None:
    context = _context(
        messages=(_visible("m", "mailbox"),),
        data_plane=_data_plane(context_goal="Keep the Context signature"),
    )
    first = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(description="Original display description"),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
        invocation=_CALLER_BOUNDARY,
    )
    changed = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(description="Revised display description"),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
        invocation=_CALLER_BOUNDARY,
    )

    assert first.data_plane_sections == changed.data_plane_sections
    assert first.provider_messages == changed.provider_messages


def test_first_request_carries_creation_signature_and_bound_handles() -> None:
    handles = (
        AgentDataPlaneHandleObservation(
            public_path="me.dashboard",
            handle_type="UserChannelHandle",
            lifecycle_kind=HandleLifecycleKind.RESOURCE,
            state=HandleStateResult(
                kind="dashboard",
                identity={
                    "context_id": _OWNER,
                    "channel_id": "dashboard-channel",
                    "endpoint_id": "dashboard:owner",
                },
                reference=ReferenceState.PRESENT,
                summary="dashboard handle is present",
            ),
        ),
        AgentDataPlaneHandleObservation(
            public_path="me.next_step",
            handle_type="WorkItemHandle",
            lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
            state=HandleStateResult(
                kind="work_item",
                identity={"work_item_id": "work:next-step"},
                reference=ReferenceState.PRESENT,
                summary="work_item handle is present",
                details={"phase": "ready", "availability": "ready"},
            ),
        ),
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            messages=(_visible("bootstrap", "bootstrap mailbox"),),
            data_plane=_data_plane(context_goal="Onboard the owner").model_copy(
                update={
                    "context": AgentDataPlaneContext(
                        context_id=_OWNER,
                        goal="Onboard the owner",
                        arguments_excerpt='{"ticket": 7}',
                        return_shape_excerpt="str",
                    )
                }
            ),
        ),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(handles),
        invocation=_CALLER_BOUNDARY,
    )

    assert snapshot.retained_turns == ()
    assert tuple(message.role for message in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
    )
    (me_section,) = (
        section
        for section in snapshot.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.CONTEXT
    )
    bindings = {}
    for line in me_section.body.splitlines():
        name, separator, value = line.partition(" = ")
        if separator:
            bindings[name] = value.partition("  # ")[0]
    assert json.loads(bindings["me.goal"]) == "Onboard the owner"
    assert json.loads(bindings["me.context.args"]) == {"ticket": 7}
    assert bindings["me.context.returns"] == "str"
    (handles_section,) = (
        section
        for section in snapshot.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.HANDLES
    )
    declarations = {}
    for line in handles_section.body.splitlines():
        declaration, _, state = line.partition("  # ")
        path, _, handle_type = declaration.partition(": ")
        declarations[path] = (
            handle_type,
            dict(pair.split("=", 1) for pair in state.split()),
        )
    assert declarations["me.dashboard"] == (
        "UserChannelHandle",
        {"reference": "present"},
    )
    assert declarations["me.next_step"] == (
        "WorkItemHandle",
        {"phase": "ready", "availability": "ready", "reference": "present"},
    )


def _stored_value_graph(generation_read: NamespaceGenerationRead) -> bytes:
    generation = decode_generation(generation_read.payload)
    if not isinstance(generation, NamespaceGenerationPayload):
        raise AssertionError(
            "stored envelope must decode to a generation payload; "
            f"decoded={type(generation).__name__}"
        )
    payload = generation.value_graph
    if payload is None:
        raise AssertionError("stored generation must carry an available value graph")
    return payload


def _value_graph(value_graph_payload: bytes) -> AvailableNamespaceValueGraph:
    return AvailableNamespaceValueGraph(
        payload_size=len(value_graph_payload),
        checksum=NamespacePayloadChecksum(sha256(value_graph_payload).hexdigest()),
        payload=value_graph_payload,
    )


def _observation() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(), handles=(), variables=(), variable_memory_total_bytes=0
    )


def _manifest(
    run_id: RunId, anchor: str, payload: bytes
) -> NamespaceGenerationManifest:
    return NamespaceGenerationManifest(
        step_terminal_message_id=MessageId(
            anchor,
        ),
        committed_command_id=CommandId(f"{run_id}:{anchor}:command"),
        value_graph=_value_graph(payload),
        handle_bindings=(),
        observation=_observation(),
    )


def test_fork_boundary_lets_parent_and_child_context_evolve_independently(
    tmp_path: Path,
) -> None:
    parent, child = ContextId("parent-context"), ContextId("child-context")
    run_id = RunId("same-run")
    store = FilesystemNamespaceGenerationStore(tmp_path)
    anchor = store.write_generation(
        parent, run_id, _manifest(run_id, "anchor-1", b"parent-state-1")
    )
    source = store.read(parent, run_id, (anchor,))
    assert source is not None and _stored_value_graph(source) == b"parent-state-1"
    current_parent = store.write_generation(
        parent, run_id, _manifest(run_id, "anchor-2", b"parent-state-2")
    )
    reopened = FilesystemNamespaceGenerationStore(tmp_path)
    original = reopened.read(parent, run_id, (anchor,))
    assert original is not None and _stored_value_graph(original) == b"parent-state-1"
    assert reopened.read(child, run_id, (anchor,)) is None
    child_current = reopened.write_generation(
        child, run_id, _manifest(run_id, "anchor-3", b"child-only")
    )
    parent_read = reopened.read(parent, run_id, (current_parent,))
    child_read = reopened.read(child, run_id, (child_current,))
    assert (
        parent_read is not None
        and _stored_value_graph(parent_read) == b"parent-state-2"
    )
    assert child_read is not None and _stored_value_graph(child_read) == b"child-only"
    assert reopened.read(parent, run_id, (child_current,)) is None


@pytest.mark.parametrize("window", [0, 1, 2, 4])
async def test_restart_recovery_reproduces_live_turns_mailbox_and_code_history(
    tmp_path: Path, window: int
) -> None:
    async with _running(tmp_path) as (opened, context_id, run_id):
        for index in range(4):
            await _post(opened, context_id, run_id, f"inbox-{index}")
            command = await _start(opened, context_id, run_id, window=window)
            assert isinstance(command.data, StartStep)
            state = await opened.contexts.snapshot(context_id)
            snapshot = _snapshot(
                opened, state, run_id, command.data.step_id, window=window
            )
            await _record(opened, context_id, run_id, command.data.step_id, snapshot)
            await _end(opened, context_id, run_id)
        current = await _start(opened, context_id, run_id, window=window)
        assert isinstance(current.data, StartStep)
        live = await opened.contexts.snapshot(context_id)
        history = live.conversation.code_history
        if window < 4:
            assert history != CodeHistoryState()
        else:
            assert history == CodeHistoryState()
        assert tuple(entry.step_index for entry in history.raw_tail) == tuple(
            StepSeq(index) for index in range(4 - window)
        )
        continued = _snapshot(opened, live, run_id, current.data.step_id, window=window)
        await _record(opened, context_id, run_id, current.data.step_id, continued)
        live = await opened.contexts.snapshot(context_id)
    async with native_external_runs(tmp_path, recover=True) as reopened:
        recovered = await reopened.contexts.snapshot(context_id)
        assert recovered.conversation.code_history == history
        assert render_code_history(
            recovered.conversation.code_history
        ) == render_code_history(history)
        assert recovered.step_prompts == live.step_prompts
        assert all(
            section.kind is not AgentDataPlaneSectionKind.MEMORY_INDEX
            for section in continued.data_plane_sections
        )
        view = await _full_context(reopened, context_id, run_id, current.data.step_id)
        assert tuple(
            (message.role.value, message.content) for message in view.full_context
        ) == tuple(
            (message.role.value, message.content)
            for message in continued.provider_messages
        )
        assert view.memory_root is None
        memory_sections = (
            *continued.data_plane_sections,
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
                title="Memory Index",
                body="[Notes](notes.md)",
                placement=SectionPlacement.DEFINITION,
            ),
        )
        memory_view = view.model_dump() | {"data_plane_sections": memory_sections}
        with pytest.raises(ValidationError, match="root the Memory Index"):
            DashboardStepFullContextView.model_validate(memory_view)
        configured = DashboardStepFullContextView.model_validate(
            memory_view | {"memory_root": "memory"}
        )
        assert configured.memory_root == "memory"
        restored = assemble_recorded_prompt(current.data.step_id, recovered)
        assert restored is not None
        assert restored.retained_turns == continued.retained_turns
        visible_forms = tuple(
            None if turn.state is None else turn.state.form
            for turn in restored.retained_turns
        )
        assert (
            visible_forms
            == {
                0: (),
                1: (None,),
                2: (None, StateSegmentForm.FULL),
                4: (
                    StateSegmentForm.FULL,
                    StateSegmentForm.CHANGES,
                    StateSegmentForm.CHANGES,
                    StateSegmentForm.CHANGES,
                ),
            }[window]
        )
        assert restored.current_mailbox_content == continued.current_mailbox_content
        assert restored.provider_messages == continued.provider_messages
        assert await reopened.contexts.snapshot(context_id) == recovered


async def test_restart_preserves_each_frozen_message_identity_exactly_once(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as (opened, context_id, run_id):
        await _post(opened, context_id, run_id, "inbox-a")
        await _post(opened, context_id, run_id, "inbox-b")
        command = await _start(opened, context_id, run_id)
        assert isinstance(command.data, StartStep)
        before = await opened.contexts.snapshot(context_id)
        receipt = await opened.contexts.read_command_receipt(
            context_id, command.command_id
        )
    async with native_external_runs(tmp_path, recover=True) as reopened:
        recovered = await reopened.contexts.snapshot(context_id)
        assert recovered.step(command.data.step_id) == before.step(command.data.step_id)
        await reopened.commands.submit(
            context_id, command, deadline=actor_test_deadline()
        )
        assert await reopened.contexts.snapshot(context_id) == recovered
        assert (
            await reopened.contexts.read_command_receipt(context_id, command.command_id)
            == receipt
        )
        with pytest.raises(ContextCommandRefused):
            await reopened.commands.submit(
                context_id,
                command.model_copy(
                    update={"command_id": CommandId("conflicting-step")}
                ),
                deadline=actor_test_deadline(),
            )
        assert await reopened.contexts.snapshot(context_id) == recovered
        frozen = recovered.step(command.data.step_id).inbox_message_ids
        assert len(frozen) == len(set(frozen))
        assert {MessageId("inbox-a"), MessageId("inbox-b")} <= set(frozen)


async def test_step_inbox_has_a_single_committed_derivation_authority(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as (opened, context_id, run_id):
        await _post(opened, context_id, run_id, "only-source")
        command = await _start_command(opened, context_id, run_id)
        assert isinstance(command.data, StartStep)
        before = await opened.contexts.snapshot(context_id)
        invalid = command.model_copy(
            update={
                "command_id": CommandId("invalid-input"),
                "data": command.data.model_copy(update={"inbox_message_ids": ()}),
            }
        )
        with pytest.raises(ContextCommandRefused, match="exact committed pending lane"):
            await opened.commands.submit(
                context_id, invalid, deadline=actor_test_deadline()
            )
        assert await opened.contexts.snapshot(context_id) == before
        receipt = await opened.commands.submit(
            context_id, command, deadline=actor_test_deadline()
        )
        assert receipt.message_ids == (command.data.message_id,)
        state = await opened.contexts.snapshot(context_id)
        fact = await opened.contexts.message(context_id, command.data.message_id)
        assert isinstance(fact.data, StepStarted)
        assert (
            fact.data.step.inbox_message_ids
            == state.step(command.data.step_id).inbox_message_ids
        )
        first = _snapshot(opened, state, run_id, command.data.step_id)
        assert _snapshot(opened, state, run_id, command.data.step_id) == first
        assert first.current_inbox_message_ids == command.data.inbox_message_ids


pytestmark = [
    pytest.mark.contract_family("runtime.mailbox"),
    pytest.mark.no_dashboard_release_input,
]
