"""Invocations queue independently of durable Context identity and results."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_commands, context_message_registry
from helpers.context_execution import bind_responsible, read_responsible
from helpers.historical_step_commands import (
    START_RUN,
    START_STEP,
    RunOpeningFacts,
    StartRun,
    StartStep,
    opening_brief_message_ids,
)
from helpers.native_external_runs import (
    NativeExternalRuns,
    historical_external_runs,
    native_external_runs,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run, resolve_run_configuration
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import CancellationMode, ErrorCategory
from perdura.kernel.execution.step_interruption import StepExecutionEvidence
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.legacy.runs import original_invocation, run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.commands import CancelRun, FailRun
from perdura.kernel.run.definitions import CANCEL_RUN, FAIL_RUN
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import RunInvocation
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

SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:run-admission"),
)
OWNER = ContextId("personal")


async def _admit_command(
    opened: NativeExternalRuns, invocation: RunInvocation, *, identity: str
) -> AppendReceipt:
    state = await opened.contexts.snapshot(OWNER)
    lineage = ContextLineage(nodes=(state.record,))
    return await opened.commands.submit(
        OWNER,
        Command(
            command_id=CommandId(identity),
            name=ADMIT_RUN,
            data=AdmitRun(
                invocation=invocation,
                lineage=lineage,
                configuration=resolve_context(lineage),
                responsible=read_responsible(state),
                message_id=MessageId(f"{identity}:admitted"),
                occurred_at=OccurredAt(5),
                source=SOURCE,
                system_recovery_ceiling=3,
            ),
        ),
        deadline=actor_test_deadline(),
    )


def _owned_invocation(identity: str) -> RunInvocation:
    return RunInvocation(
        context_id=OWNER,
        run_id=RunId(identity),
        operation_id=OperationId(identity),
    )


async def _start_command(opened: NativeExternalRuns, identity: str) -> AppendReceipt:
    command_id = CommandId(f"{identity}:start")
    return await opened.commands.submit(
        OWNER,
        Command(
            command_id=command_id,
            name=START_RUN,
            data=StartRun(
                context_id=OWNER,
                run_id=RunId(identity),
                message_id=MessageId(f"{identity}:started"),
                occurred_at=OccurredAt(6),
                source=SOURCE,
                opening_facts=RunOpeningFacts(),
                opening_brief_message_ids=opening_brief_message_ids(command_id),
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def _cancel_command(opened: NativeExternalRuns, identity: str) -> AppendReceipt:
    return await opened.commands.submit(
        OWNER,
        Command(
            command_id=CommandId(f"{identity}:cancel"),
            name=CANCEL_RUN,
            data=CancelRun(
                context_id=OWNER,
                run_id=RunId(identity),
                message_id=MessageId(f"{identity}:cancelled"),
                occurred_at=OccurredAt(8),
                source=SOURCE,
            ),
        ),
        deadline=actor_test_deadline(),
    )


@pytest.mark.asyncio
async def test_ordinary_admission_after_failure_keeps_the_source_and_uses_a_new_run(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        await _admit_command(
            opened, _owned_invocation("failed-source"), identity="admit:failed-source"
        )
        error = RunFailure(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary="The source invocation failed."),
            agent_sentence="The source invocation failed.",
            exit_code=1,
        )
        await opened.commands.submit(
            OWNER,
            Command(
                command_id=CommandId("fail:failed-source"),
                name=FAIL_RUN,
                data=FailRun(
                    context_id=OWNER,
                    run_id=RunId("failed-source"),
                    message_id=MessageId("failed-source:failed"),
                    occurred_at=OccurredAt(6),
                    source=SOURCE,
                    error=error,
                    origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                    execution_evidence=StepExecutionEvidence(
                        code_began=False,
                        outcome_unknown_operation_ids=(),
                    ),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        failed = await opened.contexts.snapshot(OWNER)
        source = run_by_id(failed, RunId("failed-source"))
        assert source.phase is RunPhase.FAILED

        await _admit_command(
            opened, _owned_invocation("fresh-run"), identity="admit:fresh-run"
        )
        admitted = await opened.contexts.snapshot(OWNER)

        assert run_by_id(admitted, RunId("failed-source")) == source
        fresh = run_by_id(admitted, RunId("fresh-run"))
        assert fresh.invocation.run_id != source.invocation.run_id
        assert fresh.phase is RunPhase.QUEUED
        assert fresh.step_ids == ()
        assert admitted.conversation == failed.conversation


def _state() -> ContextState:
    context_id = ContextId("research")
    return bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Durable goal",
            ),
        )
    )


def _invoke(identity: str, *, operation: str | None = None) -> RunInvocation:
    return RunInvocation(
        context_id=ContextId("research"),
        run_id=RunId(identity),
        operation_id=OperationId(identity if operation is None else operation),
    )


def _admit(state: ContextState, invocation: RunInvocation) -> ContextState:
    return admit_run(
        state,
        invocation,
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def test_live_context_registry_cannot_admit_historical_steps() -> None:
    names = {
        definition.name
        for definition in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
    }
    assert START_RUN not in names
    assert START_STEP not in names


def test_an_unopened_context_cannot_authorize_a_run_before_its_opening() -> None:
    state = _state()
    assert state.record.opened_message_id is None
    lineage = ContextLineage(nodes=(state.record,))
    request = AdmitRun(
        invocation=_invoke("premature"),
        lineage=lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        message_id=MessageId("premature-admission"),
        occurred_at=OccurredAt(1),
        source=SOURCE,
        system_recovery_ceiling=3,
    )
    definition = next(
        definition
        for definition in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if definition.name == ADMIT_RUN
    )

    assert not definition.authorizer(request, state)
    assert state.runs == () and state.steps == ()


def test_retry_returns_the_committed_identity_without_another_invocation() -> None:
    invocation = _invoke("first")
    admitted = _admit(_state(), invocation)
    retried = _admit(admitted, invocation)
    assert retried == admitted
    assert tuple(run.invocation.run_id for run in retried.runs) == (invocation.run_id,)
    with pytest.raises(ValueError, match="operation identity"):
        _admit(admitted, _invoke("another", operation="first"))


@pytest.mark.asyncio
async def test_a_busy_context_queues_and_keeps_its_durable_goal(tmp_path: Path) -> None:
    async with historical_external_runs(tmp_path) as opened:
        initial = await opened.contexts.snapshot(OWNER)
        await _admit_command(opened, _owned_invocation("first"), identity="admit:first")
        await _start_command(opened, "first")
        await _admit_command(
            opened, _owned_invocation("second"), identity="admit:second"
        )
        queued = await opened.contexts.snapshot(OWNER)
        with pytest.raises(ValueError, match="mutating Run"):
            await _start_command(opened, "second")
        unchanged = await opened.contexts.snapshot(OWNER)
        assert unchanged == queued
        assert tuple(run.phase for run in unchanged.runs) == (
            RunPhase.RUNNING,
            RunPhase.QUEUED,
        )
        assert unchanged.record.instructions == initial.record.instructions
        assert (
            await opened.contexts.read_command_receipt(OWNER, CommandId("second:start"))
            is None
        )


@pytest.mark.asyncio
async def test_cancel_of_queued_run_leaves_context_and_other_run_addressable(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        await _admit_command(opened, _owned_invocation("first"), identity="admit:first")
        await _admit_command(
            opened, _owned_invocation("second"), identity="admit:second"
        )
        state = await opened.contexts.snapshot(OWNER)
        receipt = await _cancel_command(opened, "second")
        cancelled = await opened.contexts.snapshot(OWNER)
        assert tuple(run.phase for run in cancelled.runs) == (
            RunPhase.QUEUED,
            RunPhase.CANCELLED,
        )
        assert cancelled.record.context_id == state.record.context_id
        assert cancelled.record.instructions == state.record.instructions
        assert cancelled.record.instructions == state.record.instructions
        assert cancelled.record.lifecycle == state.record.lifecycle
        assert tuple(
            head for item in cancelled.work.items for head in item.results
        ) == tuple(item.results for item in state.work.items)
        assert run_by_id(cancelled, RunId("first")) == run_by_id(state, RunId("first"))
        assert await _cancel_command(opened, "second") == receipt
        assert await opened.contexts.snapshot(OWNER) == cancelled


@pytest.mark.asyncio
async def test_running_cancel_waits_for_step_settlement_before_reporting_terminal(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(tmp_path) as opened:
        await _admit_command(opened, _owned_invocation("first"), identity="admit:first")
        await _start_command(opened, "first")
        started = await opened.contexts.snapshot(OWNER)
        run = run_by_id(started, RunId("first"))
        pending_lane = pending_lane_from(context_message_registry())
        await opened.commands.submit(
            OWNER,
            Command(
                command_id=CommandId("first:step"),
                name=START_STEP,
                data=StartStep(
                    context_id=OWNER,
                    run_id=RunId("first"),
                    step_id=StepId("first:step"),
                    seq=StepSeq(0),
                    attempt=1,
                    inbox_message_ids=pending_inbox_ids_for_mode(
                        started, run, StepMode.NORMAL, pending_lane
                    ),
                    wake_message_ids=next_step_wake_message_ids(
                        started, run, pending_lane, context_message_registry()
                    ),
                    message_id=MessageId("first:step-started"),
                    occurred_at=OccurredAt(7),
                    source=SOURCE,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        running = await opened.contexts.snapshot(OWNER)
        await _cancel_command(opened, "first")
        cancelling = await opened.contexts.snapshot(OWNER)
        assert run_by_id(cancelling, RunId("first")).phase is RunPhase.CANCELLING
        assert (
            run_by_id(cancelling, RunId("first")).cancellation_mode
            is CancellationMode.GRACEFUL
        )
        assert cancelling.step(StepId("first:step")) == running.step(
            StepId("first:step")
        )


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_empty_identity_refuses_before_commit_and_preserves_exact_opaque_owner(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        before = await opened.contexts.snapshot(OWNER)
        with pytest.raises(ValueError):
            invalid = RunInvocation(
                context_id=OWNER,
                run_id=RunId(""),
                operation_id=OperationId("invalid"),
            )
            await _admit_command(opened, invalid, identity="invalid:empty-run")
        assert await opened.contexts.snapshot(OWNER) == before
        assert (
            await opened.contexts.read_command_receipt(
                OWNER, CommandId("invalid:empty-run")
            )
            is None
        )
        identity = "exact:run/identity"
        await _admit_command(
            opened, _owned_invocation(identity), identity="exact:admit"
        )
        admitted = await opened.contexts.snapshot(OWNER)
        assert run_by_id(admitted, RunId(identity)).invocation.context_id == OWNER
        assert run_by_id(admitted, RunId(identity)).invocation.run_id == RunId(identity)


def test_admission_freezes_effective_settings_and_permission_input_evidence():
    initial = _state()
    configured = initial.model_copy(
        update={
            "record": initial.record.model_copy(
                update={
                    "declarations": ContextDeclarations(
                        settings=ExecutionSettings(user_timezone="UTC"),
                        permissions=PermissionConfiguration(
                            rules=(
                                ObjectPermissionRule(
                                    id="frozen-none",
                                    object=AllPermissionObjects(
                                        instance_id=LOCAL_INSTANCE_ID
                                    ),
                                    level=PermissionLevel.NONE,
                                    lifetime=PermissionRuleLifetime.CONTINUING,
                                    owner_context_id=initial.record.context_id,
                                    provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                                ),
                            )
                        ),
                    ),
                }
            )
        }
    )
    admitted = _admit(configured, _invoke("frozen"))
    revised = configured.record.model_copy(
        update={
            "revision": 1,
            "declarations": ContextDeclarations(
                settings=ExecutionSettings(user_timezone="Asia/Tokyo")
            ),
        }
    )
    assert admitted.runs[0].configuration.settings.user_timezone == "UTC"
    assert admitted.runs[0].configuration.lineage[0].revision == 0
    assert revised.revision == 1
    assert (
        admitted.runs[0].configuration.permission_scopes[0].permissions.rules[0].level
        is PermissionLevel.NONE
    )


def test_same_context_operation_identity_is_idempotent() -> None:
    invocation = _invoke("first", operation="same")
    state = _admit(_state(), invocation)
    assert _admit(state, invocation) == state


def test_admission_freezes_actual_host_defaults_instead_of_recomputing_empty_settings() -> (
    None
):
    state = _state()
    lineage = ContextLineage(nodes=(state.record,))
    configuration = resolve_context(
        lineage, defaults=ExecutionSettings(user_timezone="Asia/Singapore")
    )
    admitted = admit_run(
        state,
        _invoke("actual-defaults"),
        lineage,
        configuration=configuration,
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    assert run_by_id(admitted, RunId("actual-defaults")).configuration == configuration
    assert (
        run_by_id(admitted, RunId("actual-defaults")).configuration.origin_for(
            "user_timezone"
        )
        is None
    )
    forged = configuration.model_copy(update={"lineage": ()})
    with pytest.raises(ValueError, match="actual lineage"):
        admit_run(
            state,
            _invoke("wrong-lineage"),
            lineage,
            configuration=forged,
            responsible=read_responsible(state),
            system_recovery_ceiling=3,
        )


def test_admission_preserves_instance_default_and_context_override_origins() -> None:
    state = _state()
    record = state.record.model_copy(
        update={
            "declarations": ContextDeclarations(
                settings=ExecutionSettings(user_timezone="Asia/Singapore")
            )
        }
    )
    state = state.model_copy(update={"record": record})
    lineage = ContextLineage(nodes=(record,))
    defaults = ResolvedSettings(
        values=ExecutionSettings(
            default_model_id="model-from-instance", user_timezone="UTC"
        ),
        origin={
            "default_model_id": OwnerScopeKind.INSTANCE,
            "user_timezone": OwnerScopeKind.INSTANCE,
        },
    )
    configuration = resolve_context(lineage, defaults=defaults)

    admitted = admit_run(
        state,
        _invoke("instance-defaults"),
        lineage,
        configuration=configuration,
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )

    frozen = run_by_id(admitted, RunId("instance-defaults")).configuration
    assert frozen == configuration
    assert frozen.scope_for("default_model_id") is OwnerScopeKind.INSTANCE
    assert frozen.setting_origin_for("default_model_id").origin is None
    assert frozen.scope_for("user_timezone") is OwnerScopeKind.CONTEXT
    assert frozen.setting_origin_for("user_timezone").origin == lineage.revisions[0]


def _operator_run_flags_state():
    state = _state()
    return state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "creation_requires_activation": True,
                    "creation_message_id": MessageId("operator-creation-activated"),
                    "declarations": ContextDeclarations(
                        settings=ExecutionSettings(
                            sandbox=SandboxMode.READ_ONLY,
                            approval=ApprovalPolicy.NEVER,
                        )
                    ),
                }
            )
        }
    )


def test_operator_creation_flags_are_consumed_by_one_run_and_not_context_resolution():
    state = _operator_run_flags_state()
    lineage = ContextLineage(nodes=(state.record,))
    defaults = ExecutionSettings(
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
        network=True,
    )
    ordinary = resolve_context(lineage, defaults=defaults)
    frozen = resolve_run_configuration(state, lineage, defaults=defaults)
    assert ordinary.settings.sandbox is SandboxMode.WORKSPACE_WRITE
    assert ordinary.settings.approval is ApprovalPolicy.ON_REQUEST
    assert frozen.settings.sandbox is SandboxMode.READ_ONLY
    assert frozen.settings.approval is ApprovalPolicy.NEVER
    assert frozen.origin_for("sandbox") == lineage.revisions[-1]
    admitted = admit_run(
        state,
        _invoke("flagged"),
        lineage,
        configuration=frozen,
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    later = resolve_run_configuration(admitted, lineage, defaults=defaults)
    assert later == ordinary
    recovered = resolve_run_configuration(
        admitted, lineage, defaults=defaults, recovery_of=RunId("flagged")
    )
    assert recovered == frozen
    changed = admitted.model_copy(
        update={
            "record": admitted.record.model_copy(update={"permission_goal_epoch": 1})
        }
    )
    assert (
        resolve_run_configuration(
            changed,
            ContextLineage(nodes=(changed.record,)),
            defaults=defaults,
            recovery_of=RunId("flagged"),
        ).settings.approval
        is ApprovalPolicy.ON_REQUEST
    )


@pytest.mark.parametrize(
    "change", ["agent-created", "not-activated", "new-goal-before-first-run"]
)
def test_declarations_without_the_original_operator_activation_do_not_supply_flags(
    change,
):
    state = _operator_run_flags_state()
    updates = (
        {"creation_requires_activation": False}
        if change == "agent-created"
        else {"creation_message_id": None}
        if change == "not-activated"
        else {"permission_goal_epoch": 1}
    )
    state = state.model_copy(update={"record": state.record.model_copy(update=updates)})
    defaults = ExecutionSettings(
        sandbox=SandboxMode.WORKSPACE_WRITE, approval=ApprovalPolicy.ON_REQUEST
    )
    assert (
        resolve_run_configuration(
            state, ContextLineage(nodes=(state.record,)), defaults=defaults
        ).settings
        == defaults
    )


def test_a_run_that_recovers_another_answers_the_input_of_the_first_one():
    state = _state()
    admitted = _admit(state, _invoke("first")).runs[0]
    causes = (("first", "asked", None), ("second", "first-failed", "first"))
    runs = tuple(
        admitted.model_copy(
            update={
                "invocation": _invoke(identity).model_copy(
                    update={
                        "wake_message_id": MessageId(wake),
                        "recovery_of": None if recovered is None else RunId(recovered),
                    }
                )
            }
        )
        for identity, wake, recovered in (
            *causes,
            ("third", "second-failed", "second"),
        )
    )
    recovered_state = state.model_copy(update={"runs": runs})
    assert [
        original_invocation(recovered_state, run).input_message_id for run in runs
    ] == [MessageId("asked")] * 3
