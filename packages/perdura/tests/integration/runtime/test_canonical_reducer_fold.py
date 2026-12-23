"""Native Context/Run reducer invariants and public Run usage accounting.

Migration map from the retired Task/Step fold:

- Step count/index arithmetic is asserted against ContextState and Run-owned
  StepProjection records in ``test_run_step_accumulation_matches_reference``.
- Last-writer wait reasons and valid lifecycle continuity now use Run commands
  and RunPhase in ``test_run_wait_reason_is_last_committed_and_deterministic``
  and ``test_run_lifecycle_follows_committed_transitions``.
- The retired TaskTransitionError string contract is replaced by the native
  reducer's StepExitRecorded phase projection check in
  ``test_run_fold_rejects_a_misprojected_step_exit_phase``.
- Online command emission, offline reduction, and checkpoint suffix replay
  remain directly compared by their corresponding tests below.
- The Task restart-request audit Message had no native Run fact owner. Its
  duplicate-message no-op assertion is retired; native command receipt replay
  remains asserted in
  ``test_context_run_execution.test_native_run_return_and_queued_cancel_recover_exact_step``.
- Public usage still compares RunOutcome totals with its exact Run's Steps, now
  addressed by ``context_id`` and ``run_id``.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass

import pytest
from helpers.context_completion import RunOutcome, wait_for_context_completion
from helpers.context_execution import bind_responsible, read_responsible
from helpers.historical_step_commands import (
    RECORD_STEP_EXIT,
    START_RUN,
    START_STEP,
    RunOpeningFacts,
    StartRun,
    StartStep,
    opening_brief_message_ids,
)
from helpers.historical_step_commands import (
    historical_run_command_definitions as run_command_definitions,
)
from helpers.http_app import read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.python_values import python_value_ref
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_context import runtime_context
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageReducer
from perdura.abi.notice.message_name import MessageName
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.usage import job_spend
from perdura.kernel.messaging.command import CommandDefinition
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.commands import RecordStepExit, RunContinue, RunReturn, RunWait
from perdura.kernel.run.definitions import run_message_definitions
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import STEP_EXIT_RECORDED
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.reducer import reduce_run_message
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
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

_CONTEXT_ID = ContextId("canonical-fold-context")
_RUN_ID = RunId("canonical-fold-run")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("canonical-fold-test"),
)
_RUN_PROGRAM = execute_python_turn(
    "Executing the requested step.", return_expression("{'answer': 42}")
)


@dataclass(frozen=True)
class _RunFoldHarness:
    commands: dict[str, CommandDefinition]
    reducers: dict[MessageName, MessageReducer]
    message_definitions: EffectiveMessageDefinitionRegistry


def _run_fold_harness() -> _RunFoldHarness:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=(),
    )
    registry.close()
    message_definitions, _installer = compose_effective_message_definition_registry(
        registry
    )
    commands = {
        str(definition.name): definition
        for definition in run_command_definitions(
            # The generated Steps are identical filler for the fold; the
            # no-progress limit is not what this property is about.
            ExecutionConfig(
                runtime_operation_timeout_seconds=5,
                max_code_runs_without_progress=1_000,
            ),
            message_definitions=message_definitions,
        )
    }
    reducers = {
        definition.name: definition.reducer for definition in run_message_definitions()
    }
    return _RunFoldHarness(
        commands=commands,
        reducers=reducers,
        message_definitions=message_definitions,
    )


def _initial_run_state() -> ContextState:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Canonical fold",
                instructions="Exercise native Run facts",
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    return admit_run(
        state,
        RunInvocation(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            operation_id=OperationId("canonical-fold-invocation"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def _apply_command(
    harness: _RunFoldHarness,
    state: ContextState,
    name: object,
    data: object,
    log: list[Message],
) -> ContextState:
    definition = harness.commands[str(name)]
    emitted = definition.decision(data, state)
    for message in emitted:
        reducer = harness.reducers.get(message.meta.name)
        if reducer is None:
            # Opening briefs, reports and other domain facts remain with their
            # own registered reducers; this fold contains only Run authority.
            continue
        reduced = reducer(state, message)
        if not isinstance(reduced, ContextState):
            raise AssertionError("Run reducer must return ContextState")
        state = reduced
        log.append(message)
    return state


def _start_run(
    harness: _RunFoldHarness,
    state: ContextState,
    log: list[Message],
) -> ContextState:
    command_id = CommandId("canonical-run-start")
    return _apply_command(
        harness,
        state,
        START_RUN,
        StartRun(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            message_id=MessageId("canonical-run-started"),
            occurred_at=OccurredAt(1),
            source=_SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(command_id),
        ),
        log,
    )


def _start_step(
    harness: _RunFoldHarness,
    state: ContextState,
    log: list[Message],
) -> ContextState:
    run = state.run(_RUN_ID)
    if run.attempt is None:
        raise AssertionError("Started Run must have an attempt")
    index = state.next_step_seq()
    lane = pending_lane_from(harness.message_definitions)
    step_id = StepId(f"canonical-step-{int(index)}")
    return _apply_command(
        harness,
        state,
        START_STEP,
        StartStep(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=step_id,
            seq=index,
            attempt=run.attempt,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, run, StepMode.NORMAL, lane
            ),
            wake_message_ids=next_step_wake_message_ids(
                state, run, lane, harness.message_definitions
            ),
            mode=StepMode.NORMAL,
            message_id=MessageId(f"canonical-step-started-{int(index)}"),
            occurred_at=OccurredAt(10 + 2 * int(index)),
            source=_SOURCE,
        ),
        log,
    )


def _step_exit_command(
    state: ContextState,
    *,
    transition: str,
    wait_reason: RunWaitReason | None = None,
) -> RecordStepExit:
    step = state.active_step(_RUN_ID)
    if step is None:
        raise AssertionError("Run must have an active Step before exit")
    output = StepOutput(
        value=python_value_ref(f"canonical-output-{int(step.seq)}"),
        value_excerpt=f"step {int(step.seq)}",
    )
    if transition == "continue":
        next_transition = RunContinue()
    elif transition == "return":
        next_transition = RunReturn(value=output.value)
    elif transition == "wait":
        next_transition = RunWait(
            message_ids=(MessageId(f"wake-input-{int(step.seq)}"),),
            reason=wait_reason,
        )
    else:
        raise ValueError(f"Unknown test transition: {transition!r}")
    return RecordStepExit(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=step.step_id,
        attempt=step.attempt,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=output,
            error=None,
        ),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            canonical_code="pass",
            runtime_context=runtime_context(
                step_index=int(step.seq),
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                step_id=step.step_id,
            ),
            execution_result=output,
            text_output=StepTextOutput(),
        ),
        transition=next_transition,
        message_id=MessageId(f"canonical-step-exit-{int(step.seq)}"),
        occurred_at=OccurredAt(11 + 2 * int(step.seq)),
        source=_SOURCE,
    )


def _exit_step(
    harness: _RunFoldHarness,
    state: ContextState,
    log: list[Message],
    *,
    transition: str,
    wait_reason: RunWaitReason | None = None,
) -> ContextState:
    return _apply_command(
        harness,
        state,
        RECORD_STEP_EXIT,
        _step_exit_command(state, transition=transition, wait_reason=wait_reason),
        log,
    )


def _drive_online() -> tuple[ContextState, ContextState, tuple[Message, ...]]:
    harness = _run_fold_harness()
    initial = _initial_run_state()
    state = initial
    log: list[Message] = []
    state = _start_run(harness, state, log)
    for index in range(2):
        state = _start_step(harness, state, log)
        state = _exit_step(
            harness,
            state,
            log,
            transition="return" if index == 1 else "continue",
        )
    return initial, state, tuple(log)


@given(step_count=st.integers(min_value=0, max_value=6))
def test_run_step_accumulation_matches_reference_arithmetic(step_count: int) -> None:
    harness = _run_fold_harness()
    state = _start_run(harness, _initial_run_state(), [])
    log: list[Message] = []

    for _ in range(step_count):
        state = _start_step(harness, state, log)
        state = _exit_step(harness, state, log, transition="continue")

    run = state.run(_RUN_ID)
    owned_steps = state.steps_of(_RUN_ID)
    assert len(owned_steps) == step_count
    assert state.next_step_seq() == StepSeq(step_count)
    assert run.step_ids == tuple(step.step_id for step in owned_steps)
    assert [int(step.seq) for step in owned_steps] == list(range(step_count))


@pytest.mark.parametrize(
    "kind", (RunWaitReasonKind.REQUESTED, RunWaitReasonKind.REQUESTED_SIGNAL_SWALLOWED)
)
def test_a_wait_retains_its_committed_reason_at_execution_settlement(
    kind: RunWaitReasonKind,
) -> None:
    harness = _run_fold_harness()
    states = []
    for _ in range(2):
        state = _start_run(harness, _initial_run_state(), [])
        state = _start_step(harness, state, [])
        state = _exit_step(
            harness, state, [], transition="wait", wait_reason=RunWaitReason(kind=kind)
        )
        states.append(state)
    assert states[0] == states[1]
    stopped = states[0].run(_RUN_ID)
    assert stopped.phase is RunPhase.WAITING
    assert stopped.settled_at is not None
    assert stopped.wait_reason == RunWaitReason(kind=kind)


@given(continuing_steps=st.integers(min_value=0, max_value=6))
def test_run_lifecycle_follows_committed_transitions(
    continuing_steps: int,
) -> None:
    harness = _run_fold_harness()
    state = _start_run(harness, _initial_run_state(), [])
    log: list[Message] = []
    assert state.run(_RUN_ID).phase is RunPhase.RUNNING

    for index in range(continuing_steps):
        state = _start_step(harness, state, log)
        state = _exit_step(harness, state, log, transition="continue")
        assert state.run(_RUN_ID).phase is RunPhase.RUNNING
        assert state.next_step_seq() == StepSeq(index + 1)

    state = _start_step(harness, state, log)
    state = _exit_step(harness, state, log, transition="return")
    assert state.run(_RUN_ID).phase is RunPhase.SUCCEEDED
    assert len(state.steps_of(_RUN_ID)) == continuing_steps + 1
    assert state.run(_RUN_ID).step_ids == tuple(
        step.step_id for step in state.steps_of(_RUN_ID)
    )


def test_run_fold_rejects_a_misprojected_step_exit_phase() -> None:
    harness = _run_fold_harness()
    state = _start_run(harness, _initial_run_state(), [])
    state = _start_step(harness, state, [])
    command = _step_exit_command(state, transition="continue")
    emitted = harness.commands[str(RECORD_STEP_EXIT)].decision(command, state)
    exit_message = next(
        message for message in emitted if message.meta.name == STEP_EXIT_RECORDED
    )
    invalid_message = exit_message.model_copy(
        update={
            "data": exit_message.data.model_copy(update={"phase": RunPhase.WAITING})
        }
    )

    with pytest.raises(ValueError):
        reduce_run_message(state, invalid_message)


def test_online_command_emission_equals_offline_run_fold() -> None:
    initial, online, log = _drive_online()

    offline = functools.reduce(reduce_run_message, log, initial)

    assert offline == online
    assert online.run(_RUN_ID).phase is RunPhase.SUCCEEDED


@given(cut=st.integers(min_value=0, max_value=32))
def test_checkpoint_is_only_a_cache_whose_removal_cannot_change_the_result(
    cut: int,
) -> None:
    initial, online, log = _drive_online()
    bounded_cut = min(cut, len(log))

    full = functools.reduce(reduce_run_message, log, initial)
    checkpoint = functools.reduce(reduce_run_message, log[:bounded_cut], initial)
    restored = functools.reduce(reduce_run_message, log[bounded_cut:], checkpoint)

    assert full == online
    assert restored == full


async def _execute_run(client: Client, task: str) -> RunOutcome:
    result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        client, RemoteContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


@pytest.mark.asyncio(loop_scope="session")
async def test_run_usage_accumulation_matches_reference_arithmetic(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_RUN_PROGRAM,))
    result = await _execute_run(host.sdk, "account model usage")

    steps = await host.read(read_test_context_steps, result.context_id)
    turns = result.state.code_runs.turns
    usages = tuple(usage for turn in turns for usage in turn.usages if usage)
    reference_input = sum(usage.input_tokens or 0 for usage in usages)
    reference_output = sum(usage.output_tokens or 0 for usage in usages)
    # Each CodeRun the Dashboard lists carries the usage of the turn that
    # submitted it; the closing reply submitted no code.
    coded = tuple(
        usage for turn in turns if turn.code_run_id for usage in turn.usages if usage
    )
    assert sum(step.input_tokens for step in steps) == sum(
        usage.input_tokens or 0 for usage in coded
    )
    assert len(turns) == lane_inference.request_count

    assert reference_input > 0

    assert reference_output > 0

    usage = job_spend(result.state, result.state.record.context_id).usage

    assert usage.input_tokens == reference_input

    assert usage.output_tokens == reference_output

    assert usage.total_tokens == reference_input + reference_output

    assert usage.total_tokens == (usage.input_tokens or 0) + (usage.output_tokens or 0)


pytestmark = pytest.mark.contract_family("runtime.storage")
