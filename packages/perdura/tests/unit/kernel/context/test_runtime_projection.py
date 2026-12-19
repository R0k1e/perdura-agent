"""Native runtime bindings prove their canonical owner and activation inputs."""

from pathlib import Path

import pytest
from helpers.context_definitions import context_commands
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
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
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.execution.namespace_generation import NamespaceManifestChecksum
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.run.commands import RecordStepExit, RunContinue, StartRun, StartStep
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.runtime_projection import (
    run_activation,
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
    StepId,
    StepSeq,
)
from pydantic import ValidationError

SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


def _state() -> ContextState:
    cid = ContextId("research")
    initial = ContextState(
        record=ContextRecord(
            context_id=cid,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Research",
            instructions="Durable goal",
        ),
    )
    initial = bind_responsible(initial)
    return admit_run(
        initial,
        RunInvocation(
            context_id=cid,
            run_id=RunId("first"),
            operation_id=OperationId("invoke"),
        ),
        ContextLineage(nodes=(initial.record,)),
        configuration=resolve_context(ContextLineage(nodes=(initial.record,))),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )


def _file_policy(
    state: ContextState,
    *parents: ContextRecord,
    home: Path | None = None,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
) -> CurrentFilePolicy:
    return CurrentFilePolicy(
        instance_id=LOCAL_INSTANCE_ID,
        context_id=state.record.context_id,
        goal_epoch=state.record.permission_goal_epoch,
        lineage=ContextLineage(nodes=(*parents, state.record), approval=approval),
        home=home,
    )


def _protected(home: Path) -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(home / ".ssh" / "id_rsa"),
        ),
        level=PermissionLevel.READ,
    )


def _file_requirement() -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path="/workspace",
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ,
    )


def _rule(
    owner: ContextId, level: PermissionLevel, *, epoch: int | None = None
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=f"rule-{owner}",
        object=_file_requirement().object,
        level=level,
        owner_context_id=owner,
        lifetime=PermissionRuleLifetime.CONTINUING
        if epoch is None
        else PermissionRuleLifetime.TASK,
        goal_epoch=epoch,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _apply(state: ContextState, name: str, data) -> ContextState:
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


def _running() -> ContextState:
    return _apply(
        _state(),
        "run.start",
        StartRun(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            message_id=MessageId("started"),
            occurred_at=OccurredAt(1),
            source=SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId("actual-start-fixture")
            ),
        ),
    )


def _step(state: ContextState, mode: StepMode = StepMode.NORMAL) -> ContextState:
    return _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            seq=StepSeq(0),
            attempt=1,
            inbox_message_ids=(),
            mode=mode,
            message_id=MessageId("step-start"),
            occurred_at=OccurredAt(2),
            source=SOURCE,
        ),
    )


def test_projection_rejects_foreign_context_even_with_same_run_id() -> None:
    state = _running()
    cid = ContextId("foreign")
    foreign = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=cid,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Foreign",
                instructions="Goal",
            ),
        )
    )
    admitted = admit_run(
        foreign,
        RunInvocation(
            context_id=cid,
            run_id=RunId("first"),
            operation_id=OperationId("invoke"),
        ),
        ContextLineage(nodes=(foreign.record,)),
        configuration=resolve_context(ContextLineage(nodes=(foreign.record,))),
        responsible=read_responsible(foreign),
        system_recovery_ceiling=3,
    )
    with pytest.raises(ValueError):
        run_rebind_authority(state, admitted.runs[0], file_policy=_file_policy(state))


def test_projection_requires_current_record_and_attempt() -> None:
    state = _running()
    run = state.runs[0]
    opened = _step(state)
    with pytest.raises(ValueError):
        run_rebind_authority(opened, run, file_policy=_file_policy(opened))
    missing_attempt = run.model_copy(update={"attempt": None})
    no_attempt = state.model_copy(update={"runs": (missing_attempt,)})
    with pytest.raises(ValueError):
        run_rebind_authority(
            no_attempt, missing_attempt, file_policy=_file_policy(no_attempt)
        )
    with pytest.raises(ValidationError):
        ResolvedContext.model_validate(
            run.configuration.model_dump(exclude={"settings"})
        )


def test_step_history_does_not_replace_runtime_binding() -> None:
    state = _running()
    before = run_rebind_authority(state, state.runs[0], file_policy=_file_policy(state))
    opened = _step(state)
    after = run_rebind_authority(
        opened, opened.runs[0], file_policy=_file_policy(opened)
    )
    assert same_runtime_binding(before, after)
    with pytest.raises(ValueError):
        run_activation(opened, before, keep=2, file_policy=_file_policy(opened))
    activation = run_activation(opened, after, keep=2, file_policy=_file_policy(opened))
    assert activation.run == opened.runs[0]
    assert activation.settings == opened.runs[0].configuration.settings
    assert activation.sandbox is SandboxMode.WORKSPACE_WRITE
    assert activation.owned_generation_references == ()
    assert activation.recovery_generations == ()
    assert activation.referenced_media_digests == frozenset()


def test_current_object_rule_changes_replace_binding_without_rewriting_run_configuration() -> (
    None
):
    state = _running()
    before = run_rebind_authority(state, state.runs[0], file_policy=_file_policy(state))
    record = state.record.model_copy(
        update={
            "declarations": state.record.declarations.model_copy(
                update={
                    "permissions": PermissionConfiguration(
                        rules=(_rule(state.record.context_id, PermissionLevel.READ),)
                    )
                }
            )
        }
    )
    changed = state.model_copy(update={"record": record})
    after = run_rebind_authority(
        changed, changed.runs[0], file_policy=_file_policy(changed)
    )
    assert after.run.configuration == before.run.configuration
    assert after.file_policy.resolve((_file_requirement(),)).permits_effect
    assert not same_runtime_binding(before, after)
    assert not same_runtime_binding(after, before)
    with pytest.raises(ValueError):
        run_activation(changed, before, keep=1, file_policy=_file_policy(changed))
    assert not same_runtime_binding(before, before.model_copy(update={"attempt": 2}))
    assert not same_runtime_binding(
        before,
        before.model_copy(update={"settings": ExecutionSettings(user_timezone="UTC")}),
    )


def test_activation_restores_the_context_namespace_head() -> None:
    opened = _step(_running())
    checksum = NamespaceManifestChecksum("a" * 64)
    settled = _apply(
        opened,
        "run.record_step_exit",
        RecordStepExit(
            context_id=opened.record.context_id,
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
                namespace_manifest_sha256=checksum,
            ),
            transition=RunContinue(),
            message_id=MessageId("terminal"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
    )
    authority = run_rebind_authority(
        settled, settled.runs[0], file_policy=_file_policy(settled)
    )
    activation = run_activation(
        settled, authority, keep=1, file_policy=_file_policy(settled)
    )
    assert settled.namespace_head is not None
    assert activation.recovery_generations == (settled.namespace_head,)
    assert settled.namespace_head.run_id == RunId("first")
    assert activation.owned_generation_references == (
        settled.namespace_head.generation,
    )
    with pytest.raises(ValueError):
        run_activation(settled, authority, keep=0, file_policy=_file_policy(settled))


def test_parent_current_none_replaces_binding_without_denying_a_sandbox_read() -> None:
    state = _running()
    home = Path("/Users/someone")
    protected = _protected(home)
    parent_id = ContextId("parent")
    parent = ContextRecord(
        context_id=parent_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="Goal",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(
                rules=(_rule(parent_id, PermissionLevel.READ),)
            )
        ),
    )
    leaf = state.record.model_copy(
        update={
            "parent_context_id": parent_id,
            "declarations": ContextDeclarations(
                permissions=PermissionConfiguration(
                    rules=(_rule(state.record.context_id, PermissionLevel.READ_WRITE),)
                )
            ),
        }
    )
    state = state.model_copy(update={"record": leaf})
    before = run_rebind_authority(
        state,
        state.runs[0],
        file_policy=_file_policy(
            state, parent, home=home, approval=ApprovalPolicy.NEVER
        ),
    )
    assert before.file_policy.resolve((_file_requirement(),)).permits_effect
    assert before.file_policy.resolve((protected,)).denied == (protected,)
    changed_parent = parent.model_copy(
        update={
            "revision": parent.revision + 1,
            "declarations": ContextDeclarations(
                permissions=PermissionConfiguration(
                    rules=(_rule(parent_id, PermissionLevel.NONE),)
                )
            ),
        }
    )
    current_policy = _file_policy(
        state, changed_parent, home=home, approval=ApprovalPolicy.NEVER
    )
    after = run_rebind_authority(state, state.runs[0], file_policy=current_policy)
    assert after.file_policy.lineage.nodes == (changed_parent, leaf)
    assert after.file_policy.resolve((_file_requirement(),)).allowed == (
        _file_requirement(),
    )
    refused = after.file_policy.resolve((protected,))
    assert refused.denied == (protected,)
    assert refused.asks == ()
    assert after.run.configuration == before.run.configuration
    assert not same_runtime_binding(before, after)
    with pytest.raises(ValueError):
        run_activation(state, before, keep=1, file_policy=current_policy)


def test_goal_epoch_replaces_binding_without_revoking_a_sandbox_read() -> None:
    state = _running()
    home = Path("/Users/someone")
    protected = _protected(home)
    record = state.record.model_copy(
        update={
            "declarations": ContextDeclarations(
                permissions=PermissionConfiguration(
                    rules=(
                        _rule(
                            state.record.context_id,
                            PermissionLevel.READ,
                            epoch=state.record.permission_goal_epoch,
                        ),
                    )
                )
            )
        }
    )
    state = state.model_copy(update={"record": record})
    before = run_rebind_authority(
        state,
        state.runs[0],
        file_policy=_file_policy(state, home=home, approval=ApprovalPolicy.NEVER),
    )
    assert before.file_policy.resolve((_file_requirement(),)).permits_effect
    assert before.file_policy.resolve((protected,)).denied == (protected,)
    changed = state.model_copy(
        update={
            "record": record.model_copy(
                update={"permission_goal_epoch": record.permission_goal_epoch + 1}
            )
        }
    )
    current_policy = _file_policy(changed, home=home, approval=ApprovalPolicy.NEVER)
    after = run_rebind_authority(changed, changed.runs[0], file_policy=current_policy)
    assert after.run.configuration == before.run.configuration
    assert after.file_policy.resolve((_file_requirement(),)).allowed == (
        _file_requirement(),
    )
    assert after.file_policy.resolve((protected,)).denied == (protected,)
    assert not same_runtime_binding(before, after)
    with pytest.raises(ValueError):
        run_activation(changed, before, keep=1, file_policy=current_policy)


@pytest.mark.parametrize("explicit_flags", (False, True))
def test_native_binding_preserves_only_explicit_flags_and_current_host_evidence(
    explicit_flags: bool,
):
    state = _running()
    settings = ExecutionSettings(
        sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER, network=False
    )
    run = state.runs[0].model_copy(
        update={
            "configuration": state.runs[0].configuration.model_copy(
                update={"settings": settings}
            )
        }
    )
    if explicit_flags:
        run = run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "setting_origins": tuple(
                            origin.model_copy(
                                update={
                                    "scope": OwnerScopeKind.CONTEXT,
                                    "origin": run.configuration.lineage[-1],
                                }
                            )
                            if origin.name in ("sandbox", "approval")
                            else origin
                            for origin in run.configuration.setting_origins
                        )
                    }
                )
            }
        )
    state = state.model_copy(update={"runs": (run,)})
    entry = AlwaysAllowEntry(
        kind=EscalationKind.READ_PROTECTED, target="/protected-source"
    )
    lineage = ContextLineage(
        nodes=(state.record,),
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
        network=True,
        always_allow=(entry,),
        protected_read_roots=("/host-observed-secret",),
        instance_private_root="/instance-private",
    )
    policy = _file_policy(state).model_copy(update={"lineage": lineage})
    bound = run_rebind_authority(state, run, file_policy=policy)
    assert bound.file_policy.lineage.sandbox is (
        SandboxMode.READ_ONLY if explicit_flags else SandboxMode.WORKSPACE_WRITE
    )
    assert bound.file_policy.lineage.approval is (
        ApprovalPolicy.NEVER if explicit_flags else ApprovalPolicy.ON_REQUEST
    )
    assert bound.file_policy.lineage.network is True
    assert bound.file_policy.lineage.nodes == lineage.nodes
    assert bound.file_policy.lineage.always_allow == (entry,)
    assert (
        bound.file_policy.lineage.protected_read_roots == lineage.protected_read_roots
    )
    assert (
        bound.file_policy.lineage.instance_private_root == lineage.instance_private_root
    )
    assert bound.file_policy.model_copy(update={"lineage": lineage}) == policy
    assert policy.lineage.sandbox is SandboxMode.WORKSPACE_WRITE
    assert bound.run.configuration.settings == settings
