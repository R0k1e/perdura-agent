"""A task grant holds for its Context's current goal, and ends with it.

Stored task rules are not the sandbox authority. These cases run the canonical
commands and reducers: a settled goal and a revised goal advance the epoch and
drop task-lifetime rules, a Run that ends while its goal is pending keeps the
epoch, and a task grant for that goal is what admits a network leaving.
"""

from __future__ import annotations

from contextvars import Context

from helpers.context_definitions import context_commands
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import python_value_ref
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.metadata_commands import (
    ContextMetadataChanged,
    metadata_message_definitions,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_workspace_grants,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_interruption import StepExecutionEvidence
from perdura.kernel.run.commands import (
    FailRun,
    RecordStepExit,
    RunReturn,
    StartRun,
    StartStep,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

_CONTEXT = ContextId("watch")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


def _apply(state: ContextState, name: str, data: object) -> ContextState:
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == name
    )
    for message in definition.decision(data, state):
        reducer = next(
            item.reducer
            for item in context_message_definitions()
            if item.name == message.meta.name
        )
        result = reducer(state, message)
        assert isinstance(result, ContextState)
        state = result
    return state


def _requirement() -> PermissionRequirement:
    return PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=InstanceId("one-time-grants-hold-for-the-goal"),
            namespace=NetworkNamespace.TASK,
            host="www.example.com",
            port=443,
        ),
        level=PermissionLevel.READ,
    )


def _admitted(state: ContextState, run_id: RunId) -> ContextState:
    return admit_run(
        state,
        RunInvocation(
            context_id=_CONTEXT, run_id=run_id, operation_id=OperationId(str(run_id))
        ),
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def _with_grant(state: ContextState, run_id: RunId, name: str) -> ContextState:
    rule = ObjectPermissionRule(
        id=name,
        object=_requirement().object,
        level=PermissionLevel.READ,
        lifetime=PermissionRuleLifetime.TASK,
        owner_context_id=state.record.context_id,
        goal_epoch=state.record.permission_goal_epoch,
        provenance=PermissionRuleProvenance.APPROVED_REQUEST,
        approval_message_id=MessageId(f"{run_id}-approval"),
    )
    record = state.record
    permissions = record.declarations.permissions.model_copy(
        update={"rules": (*record.declarations.permissions.rules, rule)}
    )
    return state.model_copy(
        update={
            "record": record.model_copy(
                update={
                    "declarations": record.declarations.model_copy(
                        update={"permissions": permissions}
                    )
                }
            )
        }
    )


def _watching() -> ContextState:
    """A Context whose earlier tick holds one grant and whose current Run is stepping."""

    record = ContextRecord(
        context_id=_CONTEXT,
        parent_context_id=None,
        # A workspace record: Personal's own return never settles a goal.
        layer=AgentRole.WORKSPACE,
        title="Watch",
        instructions="Watch the price page.",
        opened_message_id=MessageId("opened"),
    )
    state = bind_responsible(
        ContextState(
            record=record,
        )
    )
    state = _with_grant(_admitted(state, RunId("tick-1")), RunId("tick-1"), "first")
    # The first tick read its price and ended; the watch goes on.
    state = state.with_execution(
        state.run(RunId("tick-1")).model_copy(update={"phase": RunPhase.SUCCEEDED})
    )
    state = _admitted(state, RunId("tick-2"))
    state = _apply(
        state,
        "run.start",
        StartRun(
            context_id=_CONTEXT,
            run_id=RunId("tick-2"),
            message_id=MessageId("started"),
            occurred_at=OccurredAt(1),
            source=_SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(CommandId("start")),
        ),
    )
    state = _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=_CONTEXT,
            run_id=RunId("tick-2"),
            step_id=StepId("step"),
            seq=StepSeq(0),
            attempt=1,
            inbox_message_ids=(),
            message_id=MessageId("step-start"),
            occurred_at=OccurredAt(2),
            source=_SOURCE,
        ),
    )
    return _with_grant(state, RunId("tick-2"), "second")


def _other() -> PermissionRequirement:
    return _requirement().model_copy(
        update={
            "object": _requirement().object.model_copy(update={"host": "other.example"})
        }
    )


def _entry() -> AlwaysAllowEntry:
    target = _requirement().object
    return AlwaysAllowEntry(
        kind=EscalationKind.NETWORK, target=f"{target.host}:{target.port}"
    )


def _policy(state: ContextState) -> CurrentFilePolicy:
    return CurrentFilePolicy(
        instance_id=InstanceId("one-time-grants-hold-for-the-goal"),
        context_id=state.record.context_id,
        goal_epoch=state.record.permission_goal_epoch,
        lineage=ContextLineage(
            nodes=(state.record,),
            network=False,
            approval=ApprovalPolicy.NEVER,
        ),
    )


def _current_access(state: ContextState):
    return _policy(state).resolve((_requirement(), _other()))


def _note_current(grants: HostApprovalGrants, state: ContextState) -> None:
    """Record a task grant inside the call that holds this goal.

    A later call does not see this contextvar. Binding that goal loads its
    store, and binding the next goal drops the earlier one.
    """

    epoch = state.record.permission_goal_epoch
    with bind_approval_grants(grants, str(state.record.context_id), epoch):
        note_workspace_grants(
            (_entry(),),
        )
        assert _policy(state).resolve((_requirement(),)).permits_effect


def _bound_access(grants: HostApprovalGrants, state: ContextState, epoch: int):
    with bind_approval_grants(grants, str(state.record.context_id), epoch):
        return _current_access(state)


def test_every_run_of_the_goal_reads_the_grants_its_earlier_runs_received() -> None:
    grants = HostApprovalGrants()
    state = _watching()
    assert state.record.declarations.permissions.rules
    bare = _current_access(state)
    assert bare.denied == (_requirement(), _other())
    assert bare.missing == bare.asks == ()
    with bind_approval_grants(
        grants, str(state.record.context_id), state.record.permission_goal_epoch
    ):
        note_workspace_grants(
            (_entry(),),
        )
        granted = _current_access(state)
        assert granted.allowed == (_requirement(),)
        assert granted.denied == (_other(),)
        assert _policy(state).resolve((_requirement(),)).permits_effect


def test_a_settled_goal_ends_every_grant_of_the_context() -> None:
    grants = HostApprovalGrants()
    state = _watching()
    epoch = state.record.permission_goal_epoch
    Context().run(lambda: _note_current(grants, state))
    value = python_value_ref("price")
    settled = _apply(
        state,
        "run.record_step_exit",
        RecordStepExit(
            context_id=_CONTEXT,
            run_id=RunId("tick-2"),
            step_id=StepId("step"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=value),
                error=None,
            ),
            transition=RunReturn(value=value),
            message_id=MessageId("returned"),
            occurred_at=OccurredAt(3),
            source=_SOURCE,
        ),
    )
    assert settled.run(RunId("tick-2")).phase is RunPhase.SUCCEEDED
    assert settled.record.permission_goal_epoch == epoch + 1
    assert not any(
        rule.lifetime is PermissionRuleLifetime.TASK
        for rule in settled.record.declarations.permissions.rules
    )
    refused = Context().run(
        lambda: _bound_access(grants, settled, settled.record.permission_goal_epoch)
    )
    assert refused.denied == (_requirement(), _other())
    assert refused.missing == refused.asks == ()
    ended = Context().run(lambda: _bound_access(grants, settled, epoch))
    assert ended.denied == (_requirement(), _other())
    assert ended.missing == ended.asks == ()


def test_a_run_that_ends_with_its_goal_pending_keeps_the_grants() -> None:
    grants = HostApprovalGrants()
    state = _watching()
    epoch = state.record.permission_goal_epoch
    Context().run(lambda: _note_current(grants, state))
    failed = _apply(
        state,
        "run.fail",
        FailRun(
            context_id=_CONTEXT,
            run_id=RunId("tick-2"),
            error=RunFailure(
                category=ErrorCategory.SANDBOX_FAILED,
                developer=DeveloperDiagnostic(summary="Runtime lost"),
                agent_sentence="Runtime lost",
                exit_code=1,
            ),
            origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
            open_step_id=StepId("step"),
            execution_evidence=StepExecutionEvidence(
                code_began=False, outcome_unknown_operation_ids=()
            ),
            message_id=MessageId("system-failed"),
            occurred_at=OccurredAt(3),
            source=_SOURCE,
        ),
    )
    assert failed.record.permission_goal_epoch == epoch
    assert any(
        rule.lifetime is PermissionRuleLifetime.TASK
        for rule in failed.record.declarations.permissions.rules
    )
    kept = Context().run(lambda: _bound_access(grants, failed, epoch))
    assert kept.allowed == (_requirement(),)
    assert kept.denied == (_other(),)


def test_a_revised_goal_ends_every_grant_of_the_context() -> None:
    grants = HostApprovalGrants()
    state = _watching()
    epoch = state.record.permission_goal_epoch
    assert state.record.lifecycle is ContextLifecycle.OPEN
    Context().run(lambda: _note_current(grants, state))
    [definition] = metadata_message_definitions()
    revised = definition.reducer(
        state,
        Message(
            meta=MessageMeta(
                id=MessageId("revised"),
                name=definition.name,
                source=_SOURCE,
                at=OccurredAt(3),
            ),
            data=ContextMetadataChanged(
                context_id=_CONTEXT,
                expected_revision=state.record.revision,
                instructions="Watch another page.",
                previous_instructions=state.record.instructions,
            ),
        ),
    )
    assert isinstance(revised, ContextState)
    assert revised.record.instructions == "Watch another page."
    assert revised.record.permission_goal_epoch == epoch + 1
    assert not any(
        rule.lifetime is PermissionRuleLifetime.TASK
        for rule in revised.record.declarations.permissions.rules
    )
    refused = Context().run(
        lambda: _bound_access(grants, revised, revised.record.permission_goal_epoch)
    )
    assert refused.denied == (_requirement(), _other())
    assert refused.missing == refused.asks == ()
    ended = Context().run(lambda: _bound_access(grants, revised, epoch))
    assert ended.denied == (_requirement(), _other())
    assert ended.missing == ended.asks == ()
