"""Native Context prompt records retain Step facts without copying its history."""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_active_run import native_active_run
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    AgentGenerationTurn,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.prompt_composition import provider_messages_text
from perdura.kernel.execution.step_prompt_record import (
    StepPromptRecord,
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED, SyscallRequested
from perdura.kernel.syscall.recorded_prompt import (
    assemble_recorded_prompt,
)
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
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

_FRONT = "static front " * 4000
_OPERATION = ActorStatePartition.CONTEXT_OPERATION.value
_PROMPT = ActorStatePartition.CONTEXT_STEP_PROMPT.value
_DEFINITION = ActorStatePartition.CONTEXT_PROMPT_DEFINITION.value


def _retained_turn(index: int) -> AgentGenerationTurn:
    return AgentGenerationTurn(
        step_id=StepId(f"prior-step-{index}"),
        step_index=StepSeq(index),
        mailbox_content=f'{{"text":"prior mailbox {index}"}}',
        completion=None,
    )


def _snapshot(*, window: int) -> AgentPromptSnapshot:
    """One recorded prompt carrying a retained window of `window` turns."""

    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        dashboard_assembly=None,
        current_step_index=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=_FRONT,
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "context",
                    "title": "Context",
                    "body": _FRONT,
                    "placement": SectionPlacement.DEFINITION,
                },
            ),
        ),
        retained_turns=tuple(_retained_turn(index) for index in range(window)),
        current_mailbox_content='{"text":"this Step\'s own mailbox"}',
        current_inbox_message_ids=(MessageId("inbox-1"),),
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
        timezone_policy=TimezonePolicy(),
    )


@pytest.mark.parametrize(
    "field", ["visible_messages", "definition_digest", "replay_retained_calls"]
)
@pytest.mark.parametrize("missing", [True, False])
def test_current_prompt_record_refuses_missing_or_null_capture(
    field: str, missing: bool
) -> None:
    record = derive_step_prompt_record(
        _snapshot(window=0), step_id=StepId("recorded-step")
    )
    payload = record.model_dump(mode="json")
    if missing:
        payload.pop(field)
    else:
        payload[field] = None
    with pytest.raises(ValueError, match=field):
        StepPromptRecord.model_validate(payload)


def test_a_present_recorded_state_requires_its_explicit_form() -> None:
    record = derive_step_prompt_record(
        _snapshot(window=0), step_id=StepId("recorded-step")
    )
    payload = record.model_dump(mode="json")
    payload["turn"]["state_form"] = None
    with pytest.raises(ValueError, match="state"):
        StepPromptRecord.model_validate(payload)


@pytest.mark.parametrize(
    "field",
    [
        "current_visible_messages",
        "context_prefix",
        "window_policy",
        "namespace_observation",
        "current_state",
    ],
)
def test_new_record_derivation_refuses_incomplete_snapshot_capture(field: str) -> None:
    snapshot = _snapshot(window=0).model_copy(update={field: None})
    with pytest.raises(ValueError):
        derive_step_prompt_record(snapshot, step_id=StepId("recorded-step"))


def _decision_command(
    *,
    context_id: ContextId,
    run_id: RunId,
    step_id: StepId,
    snapshot: AgentPromptSnapshot,
    label: str,
) -> Command:
    operation_id = OperationId(
        derive_operation_id(
            step_id=str(step_id),
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )
    command_id = CommandId(f"decision-request-{label}")
    retained_input = snapshot.model_dump(mode="json")
    return Command(
        command_id=command_id,
        name=RECORD_STEP_DECISION_REQUEST,
        data=RecordStepDecisionRequest(
            operation_id=operation_id,
            context_id=context_id,
            run_id=run_id,
            origin=StepOperationOrigin(step_id=step_id),
            request=SyscallRequest(
                name=SyscallName("model.infer"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"driver": {"kind": "llm"}, "parser_version": "v1"},
            ),
            retained_input_sha256=digest_retained_input(retained_input),
            prompt=derive_step_prompt_record(snapshot, step_id=step_id),
            definition=(
                None
                if (segment := recorded_definition_segment(snapshot)) is None
                else segment.model_dump(mode="json")
            ),
            message_id=derive_message_id(command_id, 0),
            occurred_at=200.0,
            deadline_at=None,
        ),
    )


@asynccontextmanager
async def _one_decision(root: Path, *, window: int):
    async with native_active_run(root) as (opened, context_id, run_id, step_id):
        snapshot = _snapshot(window=window)
        await opened.commands.submit(
            context_id,
            _decision_command(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                snapshot=snapshot,
                label="decision",
            ),
            deadline=actor_test_deadline(),
        )
        yield (
            opened,
            context_id,
            step_id,
            snapshot,
            context_store_path(root, context_id),
        )


def _records(store: Path, partition: str) -> tuple[tuple[str, str], ...]:
    connection = sqlite3.connect(store)
    try:
        rows = connection.execute(
            "SELECT record_key, payload_json FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (partition,),
        ).fetchall()
    finally:
        connection.close()
    return tuple((key, unpack_record_payload(payload)) for key, payload in rows)


@pytest.mark.anyio
async def test_a_decision_record_is_compact_and_the_prompt_is_in_history(
    tmp_path: Path,
) -> None:
    async with _one_decision(tmp_path, window=0) as (
        opened,
        context_id,
        step_id,
        snapshot,
        store,
    ):
        state = await opened.contexts.snapshot(context_id)
        operation = state.operations.decision_of(step_id)
        assert operation is not None
        assert set(operation.request.arguments) == {"driver", "parser_version"}
        omitted_history_field = "retained_turns"
        for partition in (_OPERATION, _PROMPT):
            for _key, payload in _records(store, partition):
                assert omitted_history_field not in payload
        recorded = _records(store, _OPERATION)[-1][1]
        assert len(recorded) < 2000, recorded[:400]
        committed = await opened.contexts.read_by_name(
            context_id, SYSCALL_REQUESTED, after=LogPosition(0), limit=1000
        )
        requests = tuple(
            item
            for _position, _version, item in committed
            if isinstance(item.data, SyscallRequested)
            and item.data.operation_id == operation.operation_id
        )
        assert len(requests) == 1
        request = requests[0]
        assert isinstance(request.data, SyscallRequested)
        assert request.meta.id == operation.request_message_id

        assembled = assemble_recorded_prompt(
            step_id,
            state,
        )
        assert assembled is not None
        assert provider_messages_text(assembled) == provider_messages_text(snapshot)
        assert len(_records(store, _DEFINITION)) == 1

        prompt = state.step_prompts.get(step_id)
        assert prompt is not None
        assert prompt.definition_digest is not None
        held = state.prompt_definitions.get(prompt.definition_digest)
        assert held is not None
        assert held.static_prompt_content == _FRONT
    assert state.step_prompts.get(step_id) is not None


@pytest.mark.anyio
async def test_a_step_writes_one_prompt_record_whatever_its_window_holds(
    tmp_path: Path,
) -> None:
    async with _one_decision(tmp_path / "small", window=2) as (
        _small,
        _context,
        _step,
        _snapshot_small,
        small_store,
    ):
        async with _one_decision(tmp_path / "large", window=40) as (
            _large,
            _large_context,
            _large_step,
            _snapshot_large,
            large_store,
        ):
            small = _records(small_store, _PROMPT)
            large = _records(large_store, _PROMPT)
            assert len(small) == len(large) == 1
            assert abs(len(small[0][1]) - len(large[0][1])) < 200
            omitted_history_field = "retained_turns"
            for store in (small_store, large_store):
                for _key, payload in _records(store, _OPERATION):
                    assert omitted_history_field not in payload


@pytest.mark.anyio
async def test_a_hot_reader_answers_from_the_record_without_reading_history(
    tmp_path: Path,
) -> None:
    async with _one_decision(tmp_path, window=6) as (
        opened,
        context_id,
        step_id,
        snapshot,
        store,
    ):
        state = await opened.contexts.snapshot(context_id)
        recorded = state.step_prompts.get(step_id)
        assert recorded is not None
        assert recorded == derive_step_prompt_record(snapshot, step_id=step_id)
        assert recorded.inbox_message_ids == snapshot.current_inbox_message_ids
        assert recorded.turn.mailbox_content == snapshot.current_mailbox_content
        assert recorded.sizes.retained_history.characters > 0
        assert recorded.sizes.provider_messages.characters > 0
        assert recorded.definition_digest is not None
        omitted_definition_body = _FRONT
        assert omitted_definition_body not in json.dumps(
            recorded.model_dump(mode="json")
        )
        definitions = opened.contexts.artifacts_for(context_id).message_definitions
    reopened = await SQLiteMessageLog.open(
        store,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
        validate_history=False,
    )
    try:
        materialization = await reopened.read_complete_state()
    finally:
        await reopened.close()
    recovered = assemble_context_state(materialization)
    assert recovered.step_prompts.get(step_id) == derive_step_prompt_record(
        snapshot, step_id=step_id
    )


pytestmark = pytest.mark.contract_family("runtime.mailbox")
