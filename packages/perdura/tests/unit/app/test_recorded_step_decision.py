from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_run_communication import families
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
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
from perdura.app.recorded_step_decision import (
    RecordedStepInputFailed,
    RecordedStepInputResolver,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.operation.deadline import OperationDeadline, create_local_deadline
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_SUCCESS,
)
from perdura.kernel.syscall.messages import (
    SyscallRequested,
)
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
)
from returns.result import Failure, Result, Success


class _ContextActorAccess:
    def __init__(self, family):
        self.family = family
        self.submission_deadlines: list[LocalDeadline] = []

    @property
    def state(self):
        return self.family.state

    @property
    def commands(self):
        return self.family.commands

    @property
    def messages(self):
        return self.family.messages

    def resident_state(self, context_id):
        assert context_id == self.family.context_id
        return self.family.state

    async def submit(self, context_id, command, *, deadline):
        self.submission_deadlines.append(deadline)
        assert context_id == self.family.context_id
        return await self.family.submit(command)


def _access(root: Path) -> _ContextActorAccess:
    family, _communication, _interactions = families(root)
    # This fixture exercises the initial decision admission, before a request exists.
    family.state = family.state.model_copy(
        update={"operations": NativeOperationState(), "step_prompts": StepPromptState()}
    )
    return _ContextActorAccess(family)


def _execution(access: _ContextActorAccess) -> CommittedStepExecution:
    state = access.state
    run = state.runs[-1]
    step = state.steps[-1]
    assert run.attempt is not None
    return CommittedStepExecution(
        layer=AgentRole.WORKSPACE,
        run=run,
        attempt=run.attempt,
        step_id=step.step_id,
        step_index=step.seq,
        step_started_message_id=MessageId(f"{step.step_id}:started"),
        agent_context=AgentContext(
            definition=AgentDefinition(
                base_instructions=("Do the task.",),
            ),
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
        occurred_at=1.0,
    )


def _completion(content: str = "No executable Python was produced.") -> ModelCompletion:
    return ModelCompletion(
        content=content,
        finish_reason="stop",
        usage=UsageMetrics(
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
        ),
    )


def _snapshot() -> AgentPromptSnapshot:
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
        static_prompt_content="system",
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "context",
                    "title": "Context",
                    "body": "{}",
                    "placement": SectionPlacement.DEFINITION,
                },
            ),
        ),
        retained_turns=(),
        current_mailbox_content="user",
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
    )


@dataclass
class _Provider:
    calls: int = 0
    preparations: int = 0
    failure: SyscallError | None = None

    async def prepare(self, execution: CommittedStepExecution) -> None:
        del execution
        self.preparations += 1

    async def produce(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, SyscallError]:
        del execution, snapshot, deadline
        self.calls += 1
        if self.failure is not None:
            return Failure(self.failure)
        return Success(_completion())


@pytest.mark.anyio
@pytest.mark.parametrize("idle_only", [False, True])
async def test_each_decision_record_has_a_fresh_finite_settlement_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, idle_only: bool
) -> None:
    access = _access(tmp_path)
    now = 100.0
    monkeypatch.setattr(anyio, "current_time", lambda: now)

    class DelayedProvider(_Provider):
        async def produce(self, execution, snapshot, deadline):
            nonlocal now
            now += 0.04
            return await super().produce(execution, snapshot, deadline)

    provider = DelayedProvider()
    settlement_seconds = 0.1
    resolver = RecordedStepInputResolver(
        context_id=access.family.context_id,
        run_id=access.family.run_id,
        access=access,
        provider=provider,
        clock=lambda: OccurredAt(1.0),
        settlement_timeout_seconds=settlement_seconds,
    )
    decision_deadline = (
        LocalDeadline.idle_only() if idle_only else create_local_deadline(0.02)
    )
    if idle_only:
        await resolver.resolve(
            _execution(access),
            _snapshot(),
            OperationDeadline(deadline_at=OccurredAt(30.0)),
            execution_deadline=decision_deadline,
        )
    else:
        with pytest.raises(RecordedStepInputFailed):
            await resolver.resolve(
                _execution(access),
                _snapshot(),
                OperationDeadline(deadline_at=OccurredAt(30.0)),
                execution_deadline=decision_deadline,
            )
    assert len(access.submission_deadlines) == 3
    request, _started, settled = access.submission_deadlines
    assert all(not deadline.is_idle_only for deadline in access.submission_deadlines)
    assert settled.monotonic_at > request.monotonic_at


@pytest.mark.anyio
async def test_completion_effect_is_bracketed_by_requested_and_succeeded_messages(
    tmp_path: Path,
) -> None:
    access = _access(tmp_path)
    provider = _Provider()
    resolver = RecordedStepInputResolver(
        context_id=access.family.context_id,
        run_id=access.family.run_id,
        access=access,
        provider=provider,
        clock=lambda: OccurredAt(1.0),
        settlement_timeout_seconds=5.0,
    )

    deadline = OperationDeadline(deadline_at=OccurredAt(30.0))
    await resolver.prepare(_execution(access))
    first = await resolver.resolve(
        _execution(access),
        _snapshot(),
        deadline,
        execution_deadline=actor_test_deadline(),
    )
    await resolver.prepare(_execution(access))
    second = await resolver.resolve(
        _execution(access),
        _snapshot(),
        deadline,
        execution_deadline=actor_test_deadline(),
    )

    assert first == second == _completion()
    assert provider.preparations == 1
    assert tuple(command.name for command in access.commands) == (
        RECORD_STEP_DECISION_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
        RECORD_SYSCALL_SUCCESS,
    )
    operation = next(
        item
        for item in access.state.operations.operations
        if item.request.name == "model.infer"
    )
    assert operation.origin == StepOperationOrigin(step_id=_execution(access).step_id)
    assert operation.request.name == "model.infer"
    # The record keeps the driver and the parser version and nothing else: the
    # prompt is the request Message's own retained input.
    assert set(operation.request.arguments) == {"driver", "parser_version"}
    recorded_prompt = access.state.step_prompts.get(_execution(access).step_id)
    assert recorded_prompt is not None
    assert recorded_prompt.contract_version == AGENT_PROMPT_CONTRACT_VERSION
    assert operation.result is not None
    assert operation.result.value == _completion().model_dump(mode="json")


@pytest.mark.anyio
async def test_failed_provider_effect_is_committed_and_never_reexecuted(
    tmp_path: Path,
) -> None:
    access = _access(tmp_path)
    provider = _Provider(
        failure=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("unavailable"),
            developer=DeveloperDiagnostic(summary="provider unavailable"),
            agent_sentence="provider unavailable",
            details={"retry_attempts": 3},
        )
    )
    resolver = RecordedStepInputResolver(
        context_id=access.family.context_id,
        run_id=access.family.run_id,
        access=access,
        provider=provider,
        clock=lambda: OccurredAt(1.0),
        settlement_timeout_seconds=5.0,
    )

    with pytest.raises(RecordedStepInputFailed, match="provider unavailable"):
        await resolver.resolve(
            _execution(access),
            _snapshot(),
            OperationDeadline(deadline_at=OccurredAt(30.0)),
            execution_deadline=actor_test_deadline(),
        )
    with pytest.raises(RecordedStepInputFailed, match="provider unavailable"):
        await resolver.resolve(
            _execution(access),
            _snapshot(),
            OperationDeadline(deadline_at=OccurredAt(30.0)),
            execution_deadline=actor_test_deadline(),
        )

    assert tuple(command.name for command in access.commands) == (
        RECORD_STEP_DECISION_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
        RECORD_SYSCALL_FAILURE,
    )
    failed = next(
        item
        for item in access.state.operations.operations
        if item.request.name == "model.infer"
    )
    assert failed.error == provider.failure


@pytest.mark.anyio
async def test_a_third_party_section_kind_is_written_into_the_recorded_operation(
    tmp_path: Path,
) -> None:
    """A rendered kind is persisted, in the `model.infer` syscall arguments.

    This is what makes the kind vocabulary a storage question and not only a
    rendering one: the string lands in the Context operation record and every
    later read of that Step re-parses it.
    """

    access = _access(tmp_path)
    resolver = RecordedStepInputResolver(
        context_id=access.family.context_id,
        run_id=access.family.run_id,
        access=access,
        provider=_Provider(),
        clock=lambda: OccurredAt(1.0),
        settlement_timeout_seconds=5.0,
    )
    original = _snapshot()
    assert original.context_prefix is not None
    snapshot = original.model_copy(
        update={
            "context_prefix": ContextPrefix(
                sections=(
                    *original.context_prefix.sections,
                    AgentDataPlaneSection(
                        kind="deployment_rules",
                        title="Deployment Rules (deploy-rules)",
                        body="Promote only on green.",
                        placement=SectionPlacement.DEFINITION,
                    ),
                )
            )
        }
    )

    await resolver.resolve(
        _execution(access),
        snapshot,
        OperationDeadline(deadline_at=OccurredAt(30.0)),
        execution_deadline=actor_test_deadline(),
    )

    request = access.messages[0].data
    assert isinstance(request, SyscallRequested)

    definition = request.definition
    assert isinstance(definition, dict)
    assert [section["kind"] for section in definition["sections"]] == [
        "context",
        "deployment_rules",
    ]
    assembled = assemble_recorded_prompt(
        _execution(access).step_id,
        access.state,
    )
    assert assembled is not None
    assert assembled.context_prefix is not None
    assert [section.kind for section in assembled.context_prefix.sections] == [
        "context",
        "deployment_rules",
    ]


@dataclass
class _LateProvider:
    """Answers only after the Step's decision deadline has passed."""

    async def prepare(self, execution: CommittedStepExecution) -> None:
        del execution

    async def produce(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, SyscallError]:
        del execution, snapshot
        await anyio.sleep(max(0.0, deadline.remaining_seconds(anyio.current_time())))
        await anyio.sleep(0.01)
        return Success(_completion())


@pytest.mark.anyio
async def test_a_completion_returned_after_the_deadline_keeps_what_it_billed(
    tmp_path: Path,
) -> None:
    """A failed inference is still counted (FAILED-USAGE-003)."""

    access = _access(tmp_path)
    resolver = RecordedStepInputResolver(
        context_id=access.family.context_id,
        run_id=access.family.run_id,
        access=access,
        provider=_LateProvider(),
        clock=lambda: OccurredAt(1.0),
        settlement_timeout_seconds=5.0,
    )

    with pytest.raises(RecordedStepInputFailed):
        await resolver.resolve(
            _execution(access),
            _snapshot(),
            OperationDeadline(deadline_at=OccurredAt(30.0)),
            execution_deadline=create_local_deadline(0.05),
        )

    error = next(
        item.error
        for item in access.state.operations.operations
        if item.request.name == "model.infer"
    )
    assert error is not None
    assert error.code == "operation_deadline_expired"
    assert error.usage == _completion().usage
    assert error.provider_called
