"""Observation search survives native Context command commit and SQLite recovery.

The excerpt, typed-plane and retained-call matrices are merged into
unit/app/test_context_search.py; this file retains the durable restart traversal.
"""

from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_commands
from helpers.long_context_history import long_context
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import (
    OperationState,
    StepOperationOrigin,
    SyscallRequest,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.tool.search_plane import SearchPlane
from perdura.app.context_search import ContextHistorySearch
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL, PARSER_VERSION
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    MessageDefinitionPublicationLoader,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)


@dataclass(frozen=True)
class _History:
    state: ContextState

    async def search_snapshot(
        self, caller: ContextCaller, context_id: ContextId
    ) -> ContextState:
        assert caller.context_id == context_id == self.state.record.context_id
        return self.state

    async def get_message(self, context_id: ContextId, message_id: MessageId) -> None:
        raise AssertionError("Retained Step search does not need native submissions")


def _snapshot(body: str) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        dashboard_assembly=None,
        current_visible_messages=(),
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="static instructions",
        context_prefix=ContextPrefix(sections=()),
        retained_turns=(),
        current_mailbox_content="[]",
        current_inbox_message_ids=(),
        observations_content=body,
        timezone_policy=TimezonePolicy(),
    )


@pytest.mark.anyio
async def test_found_after_restart_equals_the_search_before_it(tmp_path: Path) -> None:
    phrase = "quarterly compliance summary"
    body = "filler " * 200 + phrase + " more filler" * 200
    original = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    state = ContextState.model_validate(
        {
            **original.model_dump(mode="python"),
            "log_position": LogPosition(0),
            "operations": OperationState(),
            "step_prompts": StepPromptState(),
            "prompt_definitions": PromptDefinitionState(),
        }
    )
    run = state.runs[0]
    step = state.active_step(run.invocation.run_id)
    assert step is not None
    bootstrap = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        bootstrap.register(definition)
    bootstrap.close()
    definitions, installer = compose_effective_message_definition_registry(bootstrap)
    commands = CommandDefinitionRegistry()
    for definition in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    ):
        commands.register(definition)
    commands.close()
    path = tmp_path / "domain.db"
    message_log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(state.record.context_id)),
        initial_plan=plan_initial_context_state(state),
    )
    faults: list[BaseException] = []
    actor = ContextActor(
        message_log=message_log,
        initial_state=state,
        commands=commands,
        message_definitions=definitions,
        publication_loader=MagicMock(spec=MessageDefinitionPublicationLoader),
        publication_installer=installer,
        observer=LogAdvanceHub(location="Observation restart"),
        on_fault=faults.append,
        mailbox_capacity=8,
        shutdown_timeout_seconds=5,
    )
    snapshot = _snapshot(body)
    command = Command(
        command_id=CommandId("record-observation"),
        name=RECORD_STEP_DECISION_REQUEST,
        data=RecordStepDecisionRequest(
            context_id=state.record.context_id,
            run_id=run.invocation.run_id,
            operation_id=OperationId(
                derive_operation_id(
                    step_id=str(step.step_id),
                    operation_ordinal=DECISION_OPERATION_ORDINAL,
                )
            ),
            origin=StepOperationOrigin(step_id=step.step_id),
            request=SyscallRequest(
                name=MODEL_INFER_SYSCALL,
                result_authority=MessageAuthority.RUNTIME,
                arguments={
                    "driver": {
                        "kind": "llm",
                        "model_id": "model",
                        "description": "Work",
                    },
                    "parser_version": PARSER_VERSION,
                },
            ),
            retained_input_sha256=digest_retained_input(
                snapshot.model_dump(mode="json")
            ),
            prompt=derive_step_prompt_record(snapshot, step_id=step.step_id),
            definition=recorded_definition_segment(snapshot).model_dump(mode="json"),
            message_id=MessageId("decision-requested"),
            occurred_at=OccurredAt(20),
            deadline_at=None,
        ),
    )
    caller = ContextCaller(
        context_id=state.record.context_id,
        run_id=run.invocation.run_id,
        operation_id=OperationId("search"),
    )
    async with actor.running():
        await actor.ref.ask(command, deadline=actor_test_deadline())
        live = await ContextHistorySearch(_History(actor.state)).search(
            caller=caller,
            context_id=caller.context_id,
            query=phrase,
            plane=SearchPlane.OBSERVATION,
            limit=10,
        )
    assert faults == []
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(state.record.context_id)),
    )
    try:
        restored = assemble_context_state(await reopened.read_complete_state())
    finally:
        await reopened.close()
    recovered = await ContextHistorySearch(_History(restored)).search(
        caller=caller,
        context_id=caller.context_id,
        query=phrase,
        plane=SearchPlane.OBSERVATION,
        limit=10,
    )
    assert live["n"] == 1
    assert recovered == live
    items = live["items"]
    assert isinstance(items, list)
    item = items[0]
    assert isinstance(item, dict)
    excerpts = item["observation"]
    assert isinstance(excerpts, list)
    excerpt = excerpts[0]
    assert isinstance(excerpt, dict)
    text = excerpt["text"]
    assert isinstance(text, str)
    assert phrase in text
