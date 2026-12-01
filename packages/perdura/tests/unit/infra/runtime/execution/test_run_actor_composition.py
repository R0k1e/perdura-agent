"""Native Step preparation retains plan, namespace and value failure contracts."""

from pathlib import Path

import pytest
from helpers.communication_state import operator_channel_state
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import encoded_python_value, python_value_ref
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_filesystem_roots,
    context_store_root,
)
from perdura.infra.runtime.execution.step_runtime_preparation import (
    BoundStepRuntimePreparationResolver,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
    WorkItemId,
)


class _Access:
    def __init__(self, state: ContextState) -> None:
        self._state = state

    def resident_state(self, context_id: ContextId) -> ContextState:
        if self._state.record.context_id != context_id:
            raise ValueError("Unexpected Context")
        return self._state


def _state(
    *,
    run_id: RunId,
    context_id: ContextId,
    phase: WorkPhase,
    arguments_ref: PythonValueRef,
) -> ContextState:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                goal="Ship it",
                goal_signature=ContextGoalSignature(arguments=arguments_ref),
            ),
            communication=operator_channel_state(str(context_id)),
        )
    )
    state = admit_run(
        state,
        RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("admit"),
        ),
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    run = state.run(run_id).model_copy(
        update={
            "phase": RunPhase.RUNNING,
            "admitted_message_id": MessageId("admitted"),
            "started_at": OccurredAt(9.5),
            "step_ids": (StepId("step-1"),),
            "attempt": AttemptOrdinal(1),
        }
    )
    step = StepProjection(
        context_id=context_id,
        run_id=run_id,
        step_id=StepId("step-1"),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("step-started"),
        started_at=OccurredAt(10),
        inbox_message_ids=(),
    )
    return state.model_copy(
        update={
            "runs": (run,),
            "steps": (step,),
            "work": WorkState(
                items=(
                    WorkItemRecord(
                        work_item_id=WorkItemId("plan"),
                        context_id=context_id,
                        goal="Read source",
                        phase=phase,
                    ),
                )
            ),
        }
    )


def _execution(run_id: RunId, arguments_ref: PythonValueRef) -> CommittedStepExecution:
    state = _state(
        run_id=run_id,
        context_id=ContextId("context-1"),
        phase=WorkPhase.READY,
        arguments_ref=arguments_ref,
    )
    return CommittedStepExecution(
        goal_signature=state.record.goal_signature,
        run=state.run(run_id),
        attempt=AttemptOrdinal(1),
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        step_started_message_id=MessageId("step-started"),
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Read source.",)),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id=state.record.context_id, goal="Read"
                ),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id="provider/model"),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=8,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        occurred_at=OccurredAt(10),
    )


def _write_arguments(instance_root: Path, context_id: ContextId) -> PythonValueRef:
    return FilesystemPythonValueRepository(
        context_store_root(instance_root, context_id)
    ).write(
        {},
        producer=PythonValueProducer(
            kind=PythonValueProducerKind.CONTEXT,
            producer_id=PythonValueProducerId(str(context_id)),
        ),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1),
    )


def _no_shown(run: RunRecord) -> tuple[tuple[str, str], ...]:
    return ()


@pytest.mark.parametrize("description", [None, "Read the exact driver instruction."])
def test_resolver_binds_explicit_context_plan(
    tmp_path: Path,
    description: str | None,
) -> None:
    run_id = RunId("run-1")
    context_id = ContextId("context-1")
    arguments_ref = _write_arguments(tmp_path, context_id)
    state = _state(
        run_id=run_id,
        context_id=context_id,
        phase=WorkPhase.READY,
        arguments_ref=arguments_ref,
    )
    run = state.run(run_id)
    state = state.model_copy(
        update={
            "runs": (
                run.model_copy(
                    update={"driver": LlmDriverSpec(description=description or "")}
                ),
            )
        }
    )
    resolver = BoundStepRuntimePreparationResolver(
        access=_Access(state),
        context_id=context_id,
        instance_root=tmp_path,
        filesystem=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=context_id,
            context_id=context_id,
            run_id=run_id,
            roots=context_filesystem_roots(tmp_path, context_id),
            user_root=(context_filesystem_roots(tmp_path, context_id)).workspace,
        ),
        shown_root_index_grants=_no_shown,
        commitment_authority=True,
        past_is_retrievable=True,
    )

    execution = _execution(run_id, arguments_ref).model_copy(
        update={"run": state.run(run_id)}
    )
    preparation = resolver.resolve(execution)

    assert preparation.context.goal == "Ship it"
    assert preparation.arguments == encoded_python_value({})
    assert len(preparation.work_item_bindings) == 1
    binding = preparation.work_item_bindings[0]
    assert binding.public_name == "read_source"
    assert binding.handle_type == "WorkItemHandle"
    assert binding.data["work_item_id"] == "plan"
    assert binding.data["phase"] == "ready"


def test_resolver_does_not_bind_terminal_plan_items(
    tmp_path: Path,
) -> None:
    run_id = RunId("run-1")
    context_id = ContextId("context-1")
    arguments_ref = _write_arguments(tmp_path, context_id)
    resolver = BoundStepRuntimePreparationResolver(
        access=_Access(
            _state(
                run_id=run_id,
                context_id=context_id,
                phase=WorkPhase.COMPLETED,
                arguments_ref=arguments_ref,
            )
        ),
        context_id=context_id,
        instance_root=tmp_path,
        filesystem=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=context_id,
            context_id=context_id,
            run_id=run_id,
            roots=context_filesystem_roots(tmp_path, context_id),
            user_root=(context_filesystem_roots(tmp_path, context_id)).workspace,
        ),
        shown_root_index_grants=_no_shown,
        commitment_authority=True,
        past_is_retrievable=True,
    )

    preparation = resolver.resolve(_execution(run_id, arguments_ref))

    assert preparation.work_item_bindings == ()


def test_the_complete_runtime_projects_the_active_work_items_it_reads(
    tmp_path: Path,
) -> None:
    run_id = RunId("run-1")
    context_id = ContextId("context-1")
    arguments_ref = _write_arguments(tmp_path, context_id)
    resolver = BoundStepRuntimePreparationResolver(
        access=_Access(
            _state(
                run_id=run_id,
                context_id=context_id,
                phase=WorkPhase.ACTIVE,
                arguments_ref=arguments_ref,
            )
        ),
        context_id=context_id,
        instance_root=tmp_path,
        filesystem=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=context_id,
            context_id=context_id,
            run_id=run_id,
            roots=context_filesystem_roots(tmp_path, context_id),
            user_root=(context_filesystem_roots(tmp_path, context_id)).workspace,
        ),
        shown_root_index_grants=_no_shown,
        commitment_authority=True,
        past_is_retrievable=True,
    )

    preparation = resolver.resolve(_execution(run_id, arguments_ref))

    assert preparation.active_work_item_ids != ()


def test_a_run_without_commitment_authority_projects_no_active_work_item(
    tmp_path: Path,
) -> None:
    """A run with no commitment authority reads no WorkItem at all."""

    run_id = RunId("run-1")
    context_id = ContextId("context-1")
    arguments_ref = _write_arguments(tmp_path, context_id)
    resolver = BoundStepRuntimePreparationResolver(
        access=_Access(
            _state(
                run_id=run_id,
                context_id=context_id,
                phase=WorkPhase.READY,
                arguments_ref=arguments_ref,
            )
        ),
        context_id=context_id,
        instance_root=tmp_path,
        filesystem=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=context_id,
            context_id=context_id,
            run_id=run_id,
            roots=context_filesystem_roots(tmp_path, context_id),
            user_root=(context_filesystem_roots(tmp_path, context_id)).workspace,
        ),
        shown_root_index_grants=_no_shown,
        commitment_authority=False,
        past_is_retrievable=True,
    )

    preparation = resolver.resolve(_execution(run_id, arguments_ref))

    assert preparation.active_work_item_ids == ()


def test_a_run_without_commitment_authority_binds_no_work_item_handle(
    tmp_path: Path,
) -> None:
    """The binding goes with the surface, or the Step cannot be prepared.

    `WorkItemHandle` is declared into the sandbox's handle registry from
    the effective module specs. With `work` withdrawn it is not declared
    there, so binding the runtime's WorkItem would make
    `resolve_declared_handle_class` raise and fail every Step of the root
    Run.
    """

    run_id = RunId("run-1")
    context_id = ContextId("context-1")
    arguments_ref = _write_arguments(tmp_path, context_id)
    resolver = BoundStepRuntimePreparationResolver(
        access=_Access(
            _state(
                run_id=run_id,
                context_id=context_id,
                phase=WorkPhase.READY,
                arguments_ref=arguments_ref,
            )
        ),
        context_id=context_id,
        instance_root=tmp_path,
        filesystem=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=context_id,
            context_id=context_id,
            run_id=run_id,
            roots=context_filesystem_roots(tmp_path, context_id),
            user_root=(context_filesystem_roots(tmp_path, context_id)).workspace,
        ),
        shown_root_index_grants=_no_shown,
        commitment_authority=False,
        past_is_retrievable=True,
    )

    preparation = resolver.resolve(_execution(run_id, arguments_ref))

    assert preparation.work_item_bindings == ()


def test_resolver_raises_when_the_arguments_blob_is_missing(
    tmp_path: Path,
) -> None:
    """PVB-001: BoundStepRuntimePreparationResolver still raises; the
    executor turns that into the typed Run failure."""

    run_id = RunId("run-1")
    context_id = ContextId("context-1")
    arguments_ref = python_value_ref(str(run_id), "arguments")
    resolver = BoundStepRuntimePreparationResolver(
        access=_Access(
            _state(
                run_id=run_id,
                context_id=context_id,
                phase=WorkPhase.READY,
                arguments_ref=arguments_ref,
            )
        ),
        context_id=context_id,
        instance_root=tmp_path,
        filesystem=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=context_id,
            context_id=context_id,
            run_id=run_id,
            roots=context_filesystem_roots(tmp_path, context_id),
            user_root=(context_filesystem_roots(tmp_path, context_id)).workspace,
        ),
        shown_root_index_grants=_no_shown,
        commitment_authority=True,
        past_is_retrievable=True,
    )

    with pytest.raises(PythonValueUnavailable) as captured:
        resolver.resolve(_execution(run_id, arguments_ref))

    assert captured.value.python_value_id == arguments_ref.python_value_id
