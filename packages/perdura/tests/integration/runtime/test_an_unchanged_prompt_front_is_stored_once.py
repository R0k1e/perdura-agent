"""A repeated prompt front is stored once, and Full Context still reads it.

The live path is a scripted Host Run. Each definition digest's body is on
exactly one ``model.infer`` request, the earliest one. When a later Step
reuses that digest, its message has ``definition=None`` and Dashboard Full
Context still equals the stored segment. When every live Step has its own
digest, a second decision against the same snapshot covers the omit.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import (
    read_test_context_state,
    read_test_run_step_context,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.native_run_communication import families
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import StepOperationOrigin, SyscallError
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.app.recorded_step_decision import RecordedStepInputResolver
from perdura.contracts.dashboard.steps import (
    DashboardPromptRole,
    DashboardStepContextAvailability,
    DashboardStepFullContextView,
)
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    CurrentState,
    FullStateReason,
    RetainedDefinitionSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_prompt_record import (
    definition_segment_digest,
    recorded_definition_segment,
)
from perdura.kernel.operation.deadline import OperationDeadline
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED, SyscallRequested
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Result, Success

_BIND_PROGRAM = execute_python_turn(
    "Binding one value the next Step returns.",
    """report = {"bound": True}""",
)

_RETURN_PROGRAM = execute_python_turn(
    "Returning the report the previous Step observed.",
    """return report""",
)

_REQUEST_ROWS = "SELECT data_json FROM message_log WHERE name = ? ORDER BY seq"


class _ContextActorAccess:
    def __init__(self, family):
        self.family = family

    @property
    def state(self):
        return self.family.state

    @property
    def messages(self):
        return self.family.messages

    def resident_state(self, context_id):
        assert context_id == self.family.context_id
        return self.family.state

    async def submit(self, context_id, command, *, deadline):
        del deadline
        assert context_id == self.family.context_id
        return await self.family.submit(command)


def _model_infer_requests(
    store_root: Path,
    context_id: ContextId,
    run_id: RunId,
) -> tuple[SyscallRequested, ...]:
    connection = sqlite3.connect(context_store_path(store_root, context_id))
    try:
        rows = connection.execute(
            _REQUEST_ROWS,
            (str(SYSCALL_REQUESTED),),
        ).fetchall()
    finally:
        connection.close()
    requests: list[SyscallRequested] = []
    for (payload,) in rows:
        request = SyscallRequested.model_validate_json(decode_payload_bytes(payload))
        if request.request.name != MODEL_INFER_SYSCALL:
            continue
        if request.context_id != context_id or request.run_id != run_id:
            continue
        requests.append(request)
    return tuple(requests)


def _stored_segment(
    state: ContextState,
    digest: str,
    body: object,
) -> RetainedDefinitionSegment:
    recorded = RetainedDefinitionSegment.model_validate(body)
    stored = state.prompt_definitions.get(digest)
    assert stored == recorded
    assert definition_segment_digest(stored) == digest
    return stored


def _one_body_per_digest(
    requests: tuple[SyscallRequested, ...],
    state: ContextState,
) -> tuple[SyscallRequested, ...]:
    """Each digest's body is on its earliest message. Later messages omit it."""

    assert len(requests) >= 2
    grouped: dict[str, list[SyscallRequested]] = {}
    for request in requests:
        assert request.prompt is not None
        digest = request.prompt.definition_digest
        assert digest is not None
        grouped.setdefault(digest, []).append(request)
    omitted: list[SyscallRequested] = []
    for digest, group in grouped.items():
        assert group[0].definition is not None
        stored = _stored_segment(state, digest, group[0].definition)
        assert stored is not None
        for later in group[1:]:
            assert later.definition is None
            assert later.prompt is not None
            assert later.prompt.definition_digest == digest
            omitted.append(later)
        bodies = [item for item in group if item.definition is not None]
        assert bodies == [group[0]]
    return tuple(omitted)


async def _assert_full_context(
    store_root: Path,
    context_id: ContextId,
    run_id: RunId,
    state: ContextState,
    request: SyscallRequested,
    stored: RetainedDefinitionSegment,
) -> None:
    assert isinstance(request.origin, StepOperationOrigin)
    step = state.step(request.origin.step_id)
    context = await read_test_run_step_context(
        store_root,
        context_id,
        run_id,
        step.step_id,
    )
    _assert_dashboard_matches(context, stored)
    rebuilt = assemble_recorded_prompt(request.origin.step_id, state)
    assert rebuilt is not None
    assert recorded_definition_segment(rebuilt) == stored


def _assert_dashboard_matches(
    context: DashboardStepFullContextView,
    stored: RetainedDefinitionSegment,
) -> None:
    assert context.availability is DashboardStepContextAvailability.AVAILABLE
    system_messages = [
        message.content
        for message in context.full_context
        if message.role is DashboardPromptRole.SYSTEM
    ]
    assert system_messages == [stored.static_prompt_content]
    assert context.capability_instruction == stored.capability_instruction
    assert context.capabilities == stored.capabilities
    assert context.data_plane_sections is not None
    definition_sections = tuple(
        section
        for section in context.data_plane_sections
        if section.placement is SectionPlacement.DEFINITION
    )
    assert definition_sections == stored.sections


def _snapshot_of(
    stored: RetainedDefinitionSegment, *, step_index: StepSeq
) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        current_state=CurrentState(
            step_index=step_index,
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=step_index,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=stored.static_prompt_content,
        capability_instruction=stored.capability_instruction,
        capabilities=stored.capabilities,
        context_prefix=ContextPrefix(sections=stored.sections),
        retained_turns=(),
        current_mailbox_content="same front",
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
    )


def _completion() -> ModelCompletion:
    return ModelCompletion(
        content="No executable Python was produced.",
        finish_reason="stop",
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
    )


def _execution(
    state: ContextState,
    run_id: RunId,
    step_id: StepId,
) -> CommittedStepExecution:
    run = state.run(run_id)
    step = state.step(step_id)
    assert run.attempt is not None
    return CommittedStepExecution(
        run=run,
        layer=AgentRole.WORKSPACE,
        attempt=run.attempt,
        step_id=step_id,
        step_index=step.seq,
        step_started_message_id=step.started_message_id,
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Do the task.",)),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id=state.record.context_id,
                    instructions=state.record.instructions,
                ),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id=run.driver.model_id),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=8,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        mode=StepMode.NORMAL,
        code_history_compaction=None,
        occurred_at=step.started_at,
    )


@dataclass
class _Provider:
    async def prepare(self, execution: CommittedStepExecution) -> None:
        del execution

    async def produce(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, SyscallError]:
        del execution, snapshot, deadline
        return Success(_completion())


async def _assert_second_decision_omits_the_body(
    state: ContextState,
    stored: RetainedDefinitionSegment,
    digest: str,
    root: Path,
) -> None:
    family, _communication, _interactions = families(root)
    family.state = family.state.model_copy(
        update={"prompt_definitions": state.prompt_definitions}
    )
    access = _ContextActorAccess(family)
    run_id = family.run_id
    step_id = family.step_id
    snapshot = _snapshot_of(stored, step_index=access.state.step(step_id).seq)
    segment = recorded_definition_segment(snapshot)
    assert definition_segment_digest(segment) == digest
    await RecordedStepInputResolver(
        context_id=family.context_id,
        run_id=run_id,
        access=access,
        provider=_Provider(),
        clock=lambda: OccurredAt(1.0),
        settlement_timeout_seconds=5.0,
    ).resolve(
        _execution(access.state, run_id, step_id),
        snapshot,
        OperationDeadline(deadline_at=OccurredAt(30.0)),
        execution_deadline=actor_test_deadline(),
    )
    requested = [
        message.data
        for message in access.messages
        if isinstance(message.data, SyscallRequested)
        and message.data.prompt is not None
    ]
    assert len(requested) == 1
    assert requested[0].definition is None
    assert requested[0].prompt is not None
    assert requested[0].prompt.definition_digest == digest
    rebuilt = assemble_recorded_prompt(step_id, access.state)
    assert rebuilt is not None
    assert recorded_definition_segment(rebuilt) == stored


@pytest.mark.asyncio(loop_scope="session")
async def test_an_unchanged_prompt_front_is_stored_once(
    tmp_path: Path,
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    store_root = host.store_root
    lane_inference.load((_BIND_PROGRAM, _RETURN_PROGRAM))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="bind a value and return it",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("unchanged-prompt-front"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_store_completion(
        host.store_root, SdkContextId(created.unwrap().context_id)
    )

    assert isinstance(result, Success), result

    run = result.unwrap()

    assert run.status is RunOutcomeStatus.RETURNED, run.error

    context_id = ContextId(run.context_id)

    state = await host.read(read_test_context_state, context_id)

    run_id = state.runs[-1].invocation.run_id

    requests = _model_infer_requests(store_root, context_id, run_id)

    omitted = _one_body_per_digest(requests, state)

    if omitted:
        request = omitted[0]
        assert request.prompt is not None
        digest = request.prompt.definition_digest
        assert digest is not None
        stored = state.prompt_definitions.get(digest)
        assert stored is not None
        await host.read(
            _assert_full_context, context_id, run_id, state, request, stored
        )
        return

    first = requests[0]

    assert first.prompt is not None

    digest = first.prompt.definition_digest

    assert digest is not None

    assert first.definition is not None

    stored = _stored_segment(state, digest, first.definition)

    await _assert_second_decision_omits_the_body(state, stored, digest, tmp_path)


pytestmark = pytest.mark.contract_family("runtime.mailbox")
