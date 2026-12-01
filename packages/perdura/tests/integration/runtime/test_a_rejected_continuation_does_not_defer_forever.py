"""Real Context decisions refuse continuations; the native Loop must rederive."""

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.native_external_runs import native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_message_id,
    derive_refused_command_settlement_id,
)
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.commands import StartRun
from perdura.kernel.run.continuation import RunContinuation, required_attempt
from perdura.kernel.run.continuation_planner import CurrentStateRunContinuationPlanner
from perdura.kernel.run.definitions import FAIL_RUN, START_RUN
from perdura.kernel.run.messages import RUN_FAILED
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    OccurredAt,
    RuntimeComponentId,
)

_CEILING = 3
_EXECUTION = StepExecutionConfig(
    runtime_operation_timeout_seconds=2, max_steps_without_progress=_CEILING
)
_SETTLE_CHECKPOINTS = 200
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("continuation-refusal-test"),
)


@dataclass
class _RefusedContinuationBuilder(CurrentStateRunContinuationPlanner):
    heal_after: int | None = None
    derivations: int = 0
    positions: list[LogPosition] = field(default_factory=list)

    def plan(self, state, run, *, enabling_message_id, occurred_at):
        self.derivations += 1
        self.positions.append(state.log_position)
        if self.heal_after is not None and self.derivations > self.heal_after:
            command_id = CommandId("accepted-continuation-rename")
            command = Command(
                command_id=command_id,
                name=CHANGE_CONTEXT_METADATA,
                data=ChangeContextMetadata(
                    context_id=state.record.context_id,
                    expected_revision=0,
                    title="Continued after a refusal",
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=OccurredAt(5),
                    source=_SOURCE,
                ),
            )
        else:
            command_id = CommandId("refused-continuation-start-run")
            command = Command(
                command_id=command_id,
                name=START_RUN,
                data=StartRun(
                    context_id=state.record.context_id,
                    run_id=run.invocation.run_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=OccurredAt(4),
                    source=_SOURCE,
                ),
            )
        return RunContinuation(
            command,
            state.record.context_id,
            run.invocation.run_id,
            required_attempt(run),
            occurred_at,
        )


class _CountingContexts:
    def __init__(self, contexts: ContextSupervisor):
        self.contexts = contexts
        self.refusals: list[Command] = []

    async def read_command_receipt(self, owner, command_id):
        return await self.contexts.read_command_receipt(owner, command_id)

    async def current(self, owner):
        return (await self.snapshot(owner)).current_view()

    async def snapshot(self, owner):
        return await self.contexts.snapshot(owner)

    def subscribe(self, owner):
        return self.contexts.subscribe(owner)

    def artifacts_for(self, owner):
        return self.contexts.artifacts_for(owner)

    async def submit(self, owner, command, *, deadline: LocalDeadline):
        try:
            return await self.contexts.submit(owner, command, deadline=deadline)
        except Exception:
            if str(command.command_id).startswith("refused-continuation-"):
                self.refusals.append(command)
            raise


class _UnusedExecutor:
    async def execute(self, directive, **kwargs):
        raise AssertionError("A refused continuation must not dispatch a Step")

    async def close(self):
        return None


@dataclass
class _RecordingFactory:
    activations: list = field(default_factory=list)

    @asynccontextmanager
    async def __call__(self, *, activation, filesystem):
        self.activations.append(activation)
        async with PythonRuntimeActor.running(
            executor=_UnusedExecutor(), mailbox_capacity=1, clock=lambda: OccurredAt(5)
        ) as actor:
            yield actor


async def _settle():
    for _ in range(_SETTLE_CHECKPOINTS):
        await anyio.lowlevel.checkpoint()


async def _admit(opened):
    response = await opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": "refused-continuation"},
        json={
            "goal": "Test a continuation refusal",
            "args": {},
            "spec": {"model_id": "model", "mcp_servers": []},
        },
    )
    assert response.status_code == 200, response.text
    owner = ContextId(response.json()["context_id"])
    await opened.conversation.dispatch_pending_context_conversation(owner)
    state = await opened.contexts.snapshot(owner)
    (execution,) = state.runs
    assert execution.phase is RunPhase.QUEUED
    assert state.record.goal == "Test a continuation refusal"
    return owner, execution.invocation.run_id


@pytest.mark.anyio
async def test_a_continuation_refused_every_time_fails_its_task_at_the_ceiling(
    tmp_path: Path,
):
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)
        builder = _RefusedContinuationBuilder()
        contexts = _CountingContexts(opened.contexts)
        factory = _RecordingFactory()
        completed = anyio.Event()

        async def complete(run):
            completed.set()

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            complete,
            owner=owner,
            continuation_planner_factory=lambda **kwargs: builder,
            execution_config=_EXECUTION,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.wait()
            await _settle()
            state = await opened.contexts.snapshot(owner)
            run = state.run(run_id)
            assert run.phase is RunPhase.FAILED
            assert run.error is not None
            assert "refused-continuation-start-run" in run.error.developer.summary
            failures = await opened.contexts.read_by_name(
                owner, RUN_FAILED, after=LogPosition(0), limit=16
            )
            assert len(failures) == 1
            assert len(contexts.refusals) == _CEILING
            assert builder.derivations == _CEILING
            assert factory.activations == []


@pytest.mark.anyio
async def test_a_refusal_is_recovered_from_without_a_duplicate_behind_it(
    tmp_path: Path,
):
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)
        builder = _RefusedContinuationBuilder(heal_after=1)
        contexts = _CountingContexts(opened.contexts)
        factory = _RecordingFactory()
        settled = anyio.Event()

        async def complete(run):
            settled.set()

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            complete,
            owner=owner,
            continuation_planner_factory=lambda **kwargs: builder,
            execution_config=_EXECUTION,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    state = await opened.contexts.snapshot(owner)
                    if (
                        state.record.title == "Continued after a refusal"
                        or state.run(run_id).phase is RunPhase.FAILED
                    ):
                        break
                    await anyio.lowlevel.checkpoint()
            await _settle()
            state = await opened.contexts.snapshot(owner)
            assert state.record.title == "Continued after a refusal"
            assert len(contexts.refusals) == 1
            assert state.run(run_id).phase is RunPhase.RUNNING
            assert (
                await opened.contexts.read_by_name(
                    owner, RUN_FAILED, after=LogPosition(0), limit=16
                )
                == ()
            )


pytestmark = pytest.mark.contract_family("runtime.execution")


@dataclass
class _SequenceBuilder(CurrentStateRunContinuationPlanner):
    sequence: tuple[str, ...]
    derivations: int = 0
    commands: dict[str, Command] = field(default_factory=dict)
    revisions: list[int] = field(default_factory=list)

    def plan(self, state, run, *, enabling_message_id, occurred_at):
        stage = self.sequence[min(self.derivations, len(self.sequence) - 1)]
        self.derivations += 1
        self.revisions.append(state.record.revision)
        command = self.commands.get(stage)
        if command is None:
            command_id = CommandId(stage)
            if stage.startswith("accepted"):
                command = Command(
                    command_id=command_id,
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=state.record.context_id,
                        expected_revision=state.record.revision,
                        title=stage,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=occurred_at,
                        source=_SOURCE,
                    ),
                )
            else:
                command = Command(
                    command_id=command_id,
                    name=START_RUN,
                    data=StartRun(
                        context_id=state.record.context_id,
                        run_id=run.invocation.run_id,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=occurred_at,
                        source=_SOURCE,
                    ),
                )
            self.commands[stage] = command
        return RunContinuation(
            command,
            state.record.context_id,
            run.invocation.run_id,
            required_attempt(run),
            occurred_at,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sequence",
    [
        (
            "refused-continuation-a",
            "refused-continuation-a",
            "refused-continuation-b",
            "refused-continuation-b",
            "accepted-final",
        ),
        (
            "refused-continuation-a",
            "refused-continuation-a",
            "accepted-first",
            "refused-continuation-a",
            "refused-continuation-a",
            "accepted-final",
        ),
    ],
)
async def test_a_different_or_accepted_continuation_resets_its_consecutive_refusals(
    tmp_path, sequence
):
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)
        builder = _SequenceBuilder(sequence)
        contexts = _CountingContexts(opened.contexts)
        factory = _RecordingFactory()

        async def complete(run):
            raise AssertionError("Reset refusals must not end this Run")

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            complete,
            owner=owner,
            continuation_planner_factory=lambda **kwargs: builder,
            execution_config=_EXECUTION,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while (
                    await opened.contexts.snapshot(owner)
                ).record.title != "accepted-final":
                    await anyio.lowlevel.checkpoint()
            await _settle()
            state = await opened.contexts.snapshot(owner)
            assert len(contexts.refusals) == 4
            assert state.run(run_id).phase is RunPhase.RUNNING
            assert (
                await opened.contexts.read_by_name(
                    owner, RUN_FAILED, after=LogPosition(0), limit=16
                )
                == ()
            )
            assert factory.activations == []
            if "accepted-first" in sequence:
                assert builder.revisions[: len(sequence)] == [0, 0, 0, 1, 1, 1]


@pytest.mark.anyio
async def test_an_unreadable_receipt_is_not_counted_as_an_uncommitted_refusal(tmp_path):
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)
        builder = _RefusedContinuationBuilder()

        class UnavailableReceipts(_CountingContexts):
            async def read_command_receipt(self, owner, command_id):
                raise LookupError("Canonical receipts are unavailable")

        contexts = UnavailableReceipts(opened.contexts)
        completed = anyio.Event()

        async def complete(run):
            completed.set()

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _RecordingFactory(),
            complete,
            owner=owner,
            continuation_planner_factory=lambda **kwargs: builder,
            execution_config=_EXECUTION,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.wait()
            state = await opened.contexts.snapshot(owner)
            run = state.run(run_id)
            assert len(contexts.refusals) == 1
            assert builder.derivations == 1
            assert run.error is not None
            assert "LookupError" in run.error.developer.summary


@pytest.mark.anyio
async def test_a_refused_queued_start_uses_the_same_ceiling_and_failure_identity(
    tmp_path,
):
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)

        class RefusedOpening(_CountingContexts):
            """Corrupt optional opening facts at the boundary; the Actor refuses."""

            async def submit(self, owner, command, *, deadline):
                if isinstance(command.data, StartRun):
                    before = await self.contexts.snapshot(owner)
                    refused = command.model_copy(
                        update={
                            "data": command.data.model_copy(
                                update={
                                    "opening_facts": None,
                                    "opening_brief_message_ids": None,
                                }
                            )
                        }
                    )
                    try:
                        return await self.contexts.submit(
                            owner, refused, deadline=deadline
                        )
                    except Exception:
                        assert await self.contexts.snapshot(owner) == before
                        self.refusals.append(command)
                        raise
                return await super().submit(owner, command, deadline=deadline)

        contexts = RefusedOpening(opened.contexts)
        completed = anyio.Event()
        factory = _RecordingFactory()

        async def complete(run):
            completed.set()

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            complete,
            owner=owner,
            execution_config=_EXECUTION,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.wait()
            await _settle()
            state = await opened.contexts.snapshot(owner)
            run = state.run(run_id)
            assert run.phase is RunPhase.FAILED
            assert run.attempt is None
            assert len(contexts.refusals) == _CEILING
            assert len({command.command_id for command in contexts.refusals}) == 1
            assert factory.activations == []
            assert run.error is not None
            assert str(contexts.refusals[0].command_id) in run.error.developer.summary
            failure_id = derive_refused_command_settlement_id(
                contexts.refusals[0].command_id, FAIL_RUN
            )
            receipt = await opened.contexts.read_command_receipt(owner, failure_id)
            assert receipt is not None
            failures = await opened.contexts.read_by_name(
                owner, RUN_FAILED, after=LogPosition(0), limit=16
            )
            assert len(failures) == 1
            assert receipt.receipt.message_ids == (failures[0][2].meta.id,)
