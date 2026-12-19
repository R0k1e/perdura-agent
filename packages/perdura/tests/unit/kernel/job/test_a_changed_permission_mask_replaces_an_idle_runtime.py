"""Ordinary Run settings stay frozen while current File policy replaces residency."""

from pathlib import Path

from helpers.context_definitions import context_commands
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import EscalationKind
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.run.commands import StartRun
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.runtime_projection import (
    run_rebind_authority,
    same_runtime_binding,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)

_CONTEXT = ContextId("permission-owner")
_RUN = RunId("admitted-run")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("permission-migration-test"),
)


def _start_run(state: ContextState) -> ContextState:
    command = StartRun(
        context_id=_CONTEXT,
        run_id=_RUN,
        message_id=MessageId("run-started"),
        occurred_at=OccurredAt(1),
        source=_SOURCE,
        opening_facts=RunOpeningFacts(),
        opening_brief_message_ids=opening_brief_message_ids(CommandId("run-start")),
    )
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == "run.start"
    )
    reducers = {item.name: item for item in context_message_definitions()}
    for message in definition.decision(command, state):
        reduced = reducers[message.meta.name].reducer(state, message)
        assert isinstance(reduced, ContextState)
        state = reduced
    return state


def test_current_file_revision_rebinds_while_admitted_settings_stay_frozen() -> None:
    initial_settings = ExecutionSettings(
        sandbox=SandboxMode.FULL_ACCESS, default_model_id="admitted-model"
    )
    target = FilesystemPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/fixture/report.md",
    )
    requirement = PermissionRequirement(object=target, level=PermissionLevel.READ)
    home = Path("/Users/someone")
    protected = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(home / ".ssh" / "id_rsa"),
        ),
        level=PermissionLevel.READ,
    )
    broad = ObjectPermissionRule(
        id="all-rw",
        object=AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    prohibition = ObjectPermissionRule(
        id="file-none",
        object=target,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Permission scope",
                instructions="Keep a Run policy snapshot",
                declarations=ContextDeclarations(
                    settings=initial_settings,
                    permissions=PermissionConfiguration(rules=(broad,)),
                ),
            ),
        )
    )
    lineage = ContextLineage(nodes=(initial.record,))
    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=_CONTEXT,
            run_id=_RUN,
            operation_id=OperationId("invoke"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    running = _start_run(admitted)
    before = run_rebind_authority(
        running,
        running.run(_RUN),
        file_policy=CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=_CONTEXT,
            goal_epoch=running.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(running.record,)),
            home=home,
        ),
    )
    later_settings = initial_settings.model_copy(
        update={"default_model_id": "future-model"}
    )
    later_record = running.record.model_copy(
        update={
            "revision": running.record.revision + 1,
            "declarations": ContextDeclarations(
                settings=later_settings,
                permissions=PermissionConfiguration(rules=(broad, prohibition)),
            ),
        }
    )
    later_state = running.model_copy(update={"record": later_record})
    after = run_rebind_authority(
        later_state,
        later_state.run(_RUN),
        file_policy=CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=_CONTEXT,
            goal_epoch=later_record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(later_record,)),
            home=home,
        ),
    )
    future_policy = resolve_context(ContextLineage(nodes=(later_record,)))

    assert before.file_policy.resolve((requirement,)).allowed == (requirement,)
    assert after.file_policy.resolve((requirement,)).allowed == (requirement,)
    before_protected = before.file_policy.resolve((protected,))
    after_protected = after.file_policy.resolve((protected,))
    assert before_protected.missing == after_protected.missing == (protected,)
    assert before_protected.asks[0].kind is EscalationKind.READ_PROTECTED
    assert after_protected.asks[0].kind is EscalationKind.READ_PROTECTED
    assert before.settings.sandbox is None
    assert after.settings.sandbox is None
    assert future_policy.settings.sandbox is None
    assert before.settings.default_model_id == "admitted-model"
    assert future_policy.settings.default_model_id == "future-model"
    assert after.settings.default_model_id == "admitted-model"
    assert before.file_policy.lineage.nodes[-1] == running.record
    assert after.file_policy.lineage.nodes[-1] == later_record
    assert not same_runtime_binding(before, after)
