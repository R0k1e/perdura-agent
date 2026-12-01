from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.agent_context import empty_agent_data_plane
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
)
from helpers.python_values import python_value_ref
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDefinition,
    AgentPromptWindowPolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.infra.persistence.context.layout import CONTEXT_RUNTIME_CACHE_AREA
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.runtime.execution.python_runtime_factory import PythonRuntimeFactory
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentProvision
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    context_namespace_generations_root,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepCompletedExit,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationFailure,
    NamespacePayloadChecksum,
)
from perdura.kernel.run.commands import RunContinue
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    StepSeq,
)

from packages.perdura.tests.helpers.actor_deadline import (
    actor_test_deadline,
)


@dataclass
class _LiveRuntime:
    executions: list[CommittedStepExecution] = field(default_factory=list)

    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del execution_deadline
        self.executions.append(execution)
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        return b"run-namespace"

    def start_without_namespace(
        self,
        *,
        expected_step_terminal_message_id: MessageId | None,
        environment_replaced: bool,
    ) -> None:
        # A fresh Step with no head asks the runtime, which records nothing.
        del expected_step_terminal_message_id, environment_replaced

    async def close(self) -> None:
        return None


@dataclass
class _LiveFactory:
    runtime: _LiveRuntime
    calls: list[tuple[Path, RunActivation, ContextFilesystemProjection]] = field(
        default_factory=list
    )

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> _LiveRuntime:
        self.calls.append((instance_root, activation, filesystem))
        return self.runtime


@dataclass
class _CheckpointObserver:
    failures: list[NamespaceGenerationFailure] = field(default_factory=list)

    def publish(self, failure: NamespaceGenerationFailure) -> None:
        self.failures.append(failure)


def _activation() -> RunActivation:
    state = state_with_active_step()
    run = state.run(RUN_ID)
    return RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("task-actor-factory"),
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,)),
        ),
        goal_signature=state.record.goal_signature,
        run=run,
        attempt=AttemptOrdinal(1),
        settings=run.configuration.settings,
    )


def _filesystem(root: Path) -> ContextFilesystemProjection:
    return build_context_filesystem_projection(
        user_namespace=FilesystemNamespace.HOST,
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        roots=ContextFilesystemRoots(
            workspace_namespace=FilesystemNamespace.HOST,
            workspace=root / "workspace",
            shared=root / "shared",
        ),
        user_root=(
            ContextFilesystemRoots(
                workspace_namespace=FilesystemNamespace.HOST,
                workspace=root / "workspace",
                shared=root / "shared",
            )
        ).workspace,
    )


@pytest.mark.anyio
async def test_factory_binds_run_runtime_and_checkpoint_to_one_context_run(
    tmp_path: Path,
) -> None:
    runtime = _LiveRuntime()
    live_factory = _LiveFactory(runtime)
    provisioning_order: list[str] = []

    async def provision_environment(
        *,
        context_id: ContextId,
        environment_root: Path,
        shared_dir: Path,
    ) -> TaskEnvironmentProvision:
        assert context_id == CONTEXT_ID
        del environment_root, shared_dir
        provisioning_order.append("environment")
        return TaskEnvironmentProvision.CREATED

    async def provision_artifacts(**_context: object) -> None:
        provisioning_order.append("artifacts")

    instance_root = tmp_path / "instance"
    with InstanceCache.open(instance_cache_root(instance_root)) as cache:
        actor_factory = PythonRuntimeFactory(
            instance_root=instance_root,
            live_step_execution_factory=live_factory,
            environment_provisioner=provision_environment,
            artifact_provisioner=provision_artifacts,
            context_runtime_cache=cache.area(CONTEXT_RUNTIME_CACHE_AREA),
            generation_observer=_CheckpointObserver(),
            mailbox_capacity=2,
            clock=lambda: OccurredAt(5.0),
        )
        activation = _activation()
        filesystem = _filesystem(tmp_path / "filesystem")
        orphan = (
            context_namespace_generations_root(instance_root, CONTEXT_ID)
            / "unreferenced-terminal"
        )
        orphan.mkdir(parents=True)
        (orphan / "partial-lane").write_bytes(b"not committed")

        async with actor_factory(activation=activation, filesystem=filesystem) as actor:
            assert provisioning_order == ["environment", "artifacts"]
            assert not orphan.exists()
            report = await actor.ref.ask(
                ExecuteCommittedStep(
                    goal_signature=activation.goal_signature,
                    run=activation.run,
                    attempt=activation.attempt,
                    step_id=STEP_ID,
                    step_index=StepSeq(0),
                    step_started_message_id=MessageId("step-started"),
                    agent_context=AgentContext(
                        definition=AgentDefinition(
                            base_instructions=("Do the task.",),
                        ),
                        data_plane=empty_agent_data_plane(),
                        visible_messages=(),
                    ),
                    settings=ExecutionSettings(),
                    prior_turns=(),
                    window_policy=AgentPromptWindowPolicy(
                        observation_window=8,
                        code_context_keep_steps=8,
                        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
                        replay_retained_calls=False,
                    ),
                    occurred_at=OccurredAt(1.0),
                ),
                deadline=actor_test_deadline(),
            )
            assert report.transition == RunContinue()
        assert len(runtime.executions) == 1
        assert not orphan.exists()
