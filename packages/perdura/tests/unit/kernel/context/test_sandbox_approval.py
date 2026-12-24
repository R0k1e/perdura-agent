"""One sandbox mode and one approval policy decide the five leavings.

A stored rule does not allow or deny a leaving. An account and a counterpart
are authorization objects: an exact grant allows, a revocation refuses, and a
sandbox or all-objects grant does not. An exact channel revocation refuses
that channel, and a missing channel rule does not. On-request asks for a
leaving. Never refuses the effect. The Agent-visible failure carries the policy category and
the refused requirement, not a pinned sentence.
"""

from contextvars import Context
from pathlib import Path, PurePath

import anyio
import pytest
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    MIGRATION_NOTICE,
    AlwaysAllowEntry,
    ApprovalPolicy,
    CommandSelector,
    EscalationKind,
    GrantExtent,
    SecurityPreset,
    command_runs_any_code,
    map_legacy_controls,
    pair_for,
    preset_for,
    stdin_digest,
)
from perdura.abi.execution.syscall import SyscallErrorCategory
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ChannelPermissionObject,
    ContextPermissionObject,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PluginBindingPermissionObject,
    PythonEnvironmentPermissionObject,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    always_allow_from_rules,
    bind_approval_grants,
    grant_scope_options,
    note_allow_once,
    note_workspace_grants,
    record_answer_grants,
    registration_allow_once,
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.kernel.security_config import SecurityConfig
from perdura.primitive.identities import ChannelId, ContextId, InstanceId, OperationId

_INSTANCE = InstanceId("sandbox-approval")
_ROOT = ContextId("root")
_CHILD = ContextId("child")
_HOME = PurePath("/Users/someone")
_AGENT = PurePath("/Users/someone/agentdir")
_WORKSPACE = PurePath("/Users/someone/work")
_PERSONAL = PurePath("/Users/someone/personal")
_PRIVATE = PurePath("/Users/someone/instance/_instance")
_ROOTS = {
    "agent_root": _AGENT,
    "workspace_root": _WORKSPACE,
    "personal_root": _PERSONAL,
    "home": _HOME,
}

_CONFINED = (SandboxMode.READ_ONLY, SandboxMode.WORKSPACE_WRITE)
_MODES = (*_CONFINED, SandboxMode.FULL_ACCESS)
_POLICIES = (ApprovalPolicy.ON_REQUEST, ApprovalPolicy.NEVER)


def _record(
    context_id: ContextId,
    parent: ContextId | None,
    *,
    settings: ExecutionSettings | None = None,
) -> ContextRecord:
    return ContextRecord(
        context_id=context_id,
        parent_context_id=parent,
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title=str(context_id),
        instructions="",
        declarations=ContextDeclarations(
            settings=ExecutionSettings() if settings is None else settings
        ),
    )


def _lineage(
    *records: ContextRecord,
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    network: bool = True,
    always_allow: tuple[AlwaysAllowEntry, ...] = (),
) -> ContextLineage:
    nodes = records or (_record(_ROOT, None),)
    return ContextLineage(
        nodes=nodes,
        sandbox=sandbox,
        approval=approval,
        network=network,
        always_allow=always_allow,
        instance_private_root=str(_PRIVATE),
    )


def _file(
    path: str,
    *,
    write: bool = False,
    namespace: FilesystemNamespace = FilesystemNamespace.HOST,
    owner: ContextId | None = None,
) -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=namespace,
            owner_context_id=owner,
            path=path,
        ),
        level=PermissionLevel.READ_WRITE if write else PermissionLevel.READ,
    )


def _shell(boundary: ExecutionEnvironmentBoundary) -> PermissionRequirement:
    return PermissionRequirement(
        object=ExecutionEnvironmentPermissionObject(
            instance_id=_INSTANCE,
            context_id=_ROOT,
            boundary=boundary,
            principal_identity="operator",
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _plugin(level: PermissionLevel) -> PermissionRequirement:
    return PermissionRequirement(
        object=PluginBindingPermissionObject(
            instance_id=_INSTANCE,
            context_id=_ROOT,
            package_name="sample.plugin",
        ),
        level=level,
    )


def _network() -> PermissionRequirement:
    return PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=_INSTANCE,
            namespace=NetworkNamespace.HOST,
            host="example.com",
            port=443,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _decide(
    requirement: PermissionRequirement,
    lineage: ContextLineage,
    *,
    ownership: tuple[PermissionRequirement, ...] = (),
) -> object:
    return resolve_context_permissions(
        lineage,
        (requirement,),
        goal_epoch=0,
        ownership=ownership,
        **_ROOTS,
    )


def test_the_agent_reads_the_boundary_refusal_for_a_never_leaving() -> None:
    outside = _file("/srv/notes.txt", write=True)
    decision = _decide(outside, _lineage(approval=ApprovalPolicy.NEVER))
    assert not decision.permits_effect
    assert decision.denied == (outside,)
    assert decision.asks == ()
    assert decision.missing == ()
    assert decision.writable_roots_only
    assert decision.refusal != ""
    error = PermissionDeniedError(
        decision.denied,
        writable_roots_only=decision.writable_roots_only,
        refusal=decision.refusal,
    )
    refused = permission_failure(error, operation_id=OperationId("effect"))
    assert refused is not None
    assert refused.category is SyscallErrorCategory.POLICY
    assert refused.code == "object_permission_denied"
    assert isinstance(refused.details, dict)
    assert refused.details["operation_id"] == "effect"
    assert refused.details["requirements"] == [outside.model_dump(mode="json")]


def test_presets_are_spellings_of_the_pair() -> None:
    assert pair_for(SecurityPreset.AUTO) == (
        SandboxMode.WORKSPACE_WRITE,
        ApprovalPolicy.ON_REQUEST,
    )
    assert pair_for(SecurityPreset.READ_ONLY) == (
        SandboxMode.READ_ONLY,
        ApprovalPolicy.ON_REQUEST,
    )
    assert pair_for(SecurityPreset.UNATTENDED) == (
        SandboxMode.WORKSPACE_WRITE,
        ApprovalPolicy.NEVER,
    )
    assert pair_for(SecurityPreset.FULL_ACCESS) == (
        SandboxMode.FULL_ACCESS,
        ApprovalPolicy.NEVER,
    )
    assert preset_for(SandboxMode.FULL_ACCESS, ApprovalPolicy.ON_REQUEST) is None
    assert preset_for(*pair_for(SecurityPreset.UNATTENDED)) is SecurityPreset.UNATTENDED


@pytest.mark.parametrize("sandbox", _MODES)
@pytest.mark.parametrize("approval", _POLICIES)
def test_workspace_write_follows_the_mode_and_outside_writes_follow_the_policy(
    sandbox: SandboxMode, approval: ApprovalPolicy
) -> None:
    inside = _file(str(_WORKSPACE / "notes.txt"), write=True)
    outside = _file("/srv/notes.txt", write=True)
    lineage = _lineage(sandbox=sandbox, approval=approval)
    inside_decision = _decide(inside, lineage)
    outside_decision = _decide(outside, lineage)
    writable = sandbox is not SandboxMode.READ_ONLY
    assert inside_decision.permits_effect is writable
    if sandbox is SandboxMode.FULL_ACCESS:
        assert outside_decision.permits_effect
        assert outside_decision.asks == ()
        return
    assert not outside_decision.permits_effect
    if approval is ApprovalPolicy.ON_REQUEST:
        assert outside_decision.missing == (outside,)
        assert outside_decision.asks[0].kind is EscalationKind.WRITE_OUTSIDE
        assert outside_decision.refusal == ""
        return
    assert outside_decision.denied == (outside,)
    assert outside_decision.asks == ()
    assert outside_decision.missing == ()
    assert outside_decision.writable_roots_only
    assert outside_decision.refusal != ""


def test_read_only_writes_the_agentdir_package_cache_and_tmp_only() -> None:
    lineage = _lineage(sandbox=SandboxMode.READ_ONLY)
    allowed = (
        _file(str(_AGENT / "state.json"), write=True),
        _file("/tmp/scratch.txt", write=True),
        _file("/private/tmp/scratch.txt", write=True),
        _file(
            "/runtime/package-cache/wheels/item",
            write=True,
            namespace=FilesystemNamespace.TASK,
            owner=_ROOT,
        ),
    )
    refused = (
        _file(str(_WORKSPACE / "notes.txt"), write=True),
        _file(str(_PERSONAL / "notes.txt"), write=True),
        _file(
            "/workspace/notes.txt",
            write=True,
            namespace=FilesystemNamespace.TASK,
            owner=_ROOT,
        ),
    )
    for requirement in allowed:
        assert _decide(requirement, lineage).permits_effect
    for requirement in refused:
        decision = _decide(requirement, lineage)
        assert decision.missing == (requirement,)
        assert decision.asks[0].kind is EscalationKind.WRITE_OUTSIDE


@pytest.mark.parametrize("level", (PermissionLevel.READ, PermissionLevel.READ_WRITE))
@pytest.mark.parametrize("sandbox", _MODES)
def test_only_a_read_only_sandbox_keeps_its_python_environment_unchanged(
    sandbox: SandboxMode, level: PermissionLevel
) -> None:
    environment = PermissionRequirement(
        object=PythonEnvironmentPermissionObject(
            instance_id=_INSTANCE, context_id=_ROOT, environment_identity="venv"
        ),
        level=level,
    )
    decision = _decide(environment, _lineage(sandbox=sandbox), ownership=(environment,))
    changes = level is PermissionLevel.READ_WRITE
    if sandbox is SandboxMode.READ_ONLY and changes:
        assert decision.missing == (environment,)
        assert decision.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    else:
        assert decision.permits_effect


def test_workspace_write_includes_personal_and_ownership_roots() -> None:
    owned = _file("/srv/owned.txt", write=True)
    lineage = _lineage(sandbox=SandboxMode.WORKSPACE_WRITE)
    allowed = (
        _file(str(_WORKSPACE / "notes.txt"), write=True),
        _file(str(_PERSONAL / "notes.txt"), write=True),
        _file(str(_AGENT / "state.json"), write=True),
        _file(
            "/workspace/notes.txt",
            write=True,
            namespace=FilesystemNamespace.TASK,
            owner=_ROOT,
        ),
        owned,
    )
    for requirement in allowed[:-1]:
        assert _decide(requirement, lineage).permits_effect
    assert _decide(owned, lineage, ownership=(owned,)).permits_effect
    assert not _decide(owned, lineage).permits_effect
    read_only = _lineage(sandbox=SandboxMode.READ_ONLY)
    assert not _decide(owned, read_only, ownership=(owned,)).permits_effect


@pytest.mark.parametrize(
    ("owner", "namespace", "path", "inside"),
    (
        (_CHILD, FilesystemNamespace.TASK, "/runtime/package-cache", True),
        (_CHILD, FilesystemNamespace.TASK, "/runtime/package-cache/wheels/item", True),
        (_ROOT, FilesystemNamespace.TASK, "/runtime/package-cache", False),
        (_CHILD, FilesystemNamespace.TASK, "/runtime/package-cache-other", False),
        (_CHILD, FilesystemNamespace.TASK, "/runtime/artifacts", False),
        (None, FilesystemNamespace.HOST, "/runtime/package-cache", False),
    ),
)
@pytest.mark.parametrize("sandbox", _CONFINED)
def test_package_cache_is_the_current_contexts_runtime_root(
    owner: ContextId | None,
    namespace: FilesystemNamespace,
    path: str,
    inside: bool,
    sandbox: SandboxMode,
) -> None:
    requirement = _file(path, write=True, namespace=namespace, owner=owner)
    decision = _decide(
        requirement,
        _lineage(_record(_ROOT, None), _record(_CHILD, _ROOT), sandbox=sandbox),
    )
    assert decision.permits_effect is inside
    if not inside:
        assert decision.missing == (requirement,)
        assert decision.asks[0].kind is EscalationKind.WRITE_OUTSIDE


@pytest.mark.parametrize("sandbox", _CONFINED)
def test_protected_paths_are_unreadable_and_a_covered_write_names_that_leaving(
    sandbox: SandboxMode,
) -> None:
    reads = (
        str(_HOME / ".ssh" / "id_rsa"),
        str(_HOME / ".aws" / "credentials"),
        str(_HOME / ".gnupg" / "pubring.kbx"),
        "/Library/Keychains/login.keychain-db",
        str(_PRIVATE / "api-token"),
    )
    lineage = _lineage(sandbox=sandbox)
    for path in reads:
        decision = _decide(_file(path), lineage)
        assert decision.missing[0] == _file(path)
        assert decision.asks[0].kind is EscalationKind.READ_PROTECTED
        assert decision.asks[0].target == path
    covered = _file(str(_HOME / ".ssh" / "id_rsa"), write=True)
    covered_decision = _decide(
        covered,
        lineage,
    )
    # Home is not a writable root, so the write leaves as an outside write.
    assert covered_decision.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    if sandbox is SandboxMode.READ_ONLY:
        return
    home_workspace = resolve_context_permissions(
        lineage,
        (covered,),
        goal_epoch=0,
        agent_root=_AGENT,
        workspace_root=_HOME,
        personal_root=_PERSONAL,
        home=_HOME,
    )
    assert home_workspace.asks[0].kind is EscalationKind.READ_PROTECTED
    ordinary = _decide(_file("/etc/hosts"), lineage)
    assert ordinary.permits_effect


@pytest.mark.parametrize("sandbox", _MODES)
def test_full_access_has_no_filesystem_boundary_and_confined_modes_protect_the_token(
    sandbox: SandboxMode,
) -> None:
    token = _file(str(_PRIVATE / "api-token"))
    decision = _decide(token, _lineage(sandbox=sandbox))
    if sandbox is SandboxMode.FULL_ACCESS:
        assert decision.permits_effect
        assert _decide(
            _file("/srv/anywhere.txt", write=True), _lineage(sandbox=sandbox)
        ).permits_effect
        return
    assert decision.asks[0].kind is EscalationKind.READ_PROTECTED


@pytest.mark.parametrize("sandbox", _MODES)
@pytest.mark.parametrize("approval", _POLICIES)
@pytest.mark.parametrize(
    ("requirement", "kind", "inside"),
    (
        (_shell(ExecutionEnvironmentBoundary.SANDBOX), None, True),
        (
            _shell(ExecutionEnvironmentBoundary.HOST),
            EscalationKind.SHELL_EXTERNAL,
            False,
        ),
        (
            _shell(ExecutionEnvironmentBoundary.ELEVATED),
            EscalationKind.SHELL_EXTERNAL,
            False,
        ),
        (_plugin(PermissionLevel.READ), None, True),
        (_plugin(PermissionLevel.READ_WRITE), EscalationKind.PLUGIN_CHANGE, False),
    ),
)
def test_shell_and_plugin_leavings_follow_the_approval_policy(
    sandbox: SandboxMode,
    approval: ApprovalPolicy,
    requirement: PermissionRequirement,
    kind: EscalationKind | None,
    inside: bool,
) -> None:
    decision = _decide(requirement, _lineage(sandbox=sandbox, approval=approval))
    if inside:
        assert decision.permits_effect
        return
    assert kind is not None
    _expect_leaving(decision, requirement, kind, approval)


@pytest.mark.parametrize("sandbox", _MODES)
@pytest.mark.parametrize("approval", _POLICIES)
@pytest.mark.parametrize("network", (True, False))
def test_network_leaves_only_when_the_person_turned_it_off(
    sandbox: SandboxMode, approval: ApprovalPolicy, network: bool
) -> None:
    requirement = _network()
    decision = _decide(
        requirement, _lineage(sandbox=sandbox, approval=approval, network=network)
    )
    if network:
        assert decision.permits_effect
        return
    _expect_leaving(decision, requirement, EscalationKind.NETWORK, approval)
    if approval is ApprovalPolicy.ON_REQUEST:
        assert decision.asks[0].target == "example.com:443"


def _expect_leaving(
    decision, requirement, kind: EscalationKind, approval: ApprovalPolicy
) -> None:
    assert not decision.permits_effect
    if approval is ApprovalPolicy.ON_REQUEST:
        assert decision.missing == (requirement,)
        assert decision.asks[0].kind is kind
        assert decision.denied == ()
        assert decision.refusal == ""
        return
    assert decision.denied == (requirement,)
    assert decision.asks == ()
    assert decision.missing == ()
    assert decision.refusal != ""


@pytest.mark.parametrize("kind", tuple(EscalationKind))
def test_allow_once_and_always_allow_permit_the_leaving(kind: EscalationKind) -> None:
    requirement, target = _leaving_for(kind)
    entry = AlwaysAllowEntry(kind=kind, target=target)
    lineage = _lineage(
        sandbox=SandboxMode.READ_ONLY,
        approval=ApprovalPolicy.NEVER,
        network=False,
    )
    refused = _decide(requirement, lineage)
    assert refused.denied == (requirement,)
    assert refused.asks == ()
    assert not refused.permits_effect
    always = _lineage(
        sandbox=SandboxMode.READ_ONLY,
        approval=ApprovalPolicy.NEVER,
        network=False,
        always_allow=(entry,),
    )
    assert _decide(requirement, always).permits_effect

    def once() -> None:
        note_allow_once((entry,))
        assert _decide(requirement, lineage).permits_effect

    Context().run(once)
    after = _decide(requirement, lineage)
    assert after.denied == (requirement,)
    assert after.asks == ()
    assert not after.permits_effect


def test_a_workspace_answer_held_on_a_host_reaches_only_its_context_and_epoch() -> None:
    requirement, target = _leaving_for(EscalationKind.WRITE_OUTSIDE)
    entry = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=target)
    lineage = _lineage(
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
    )

    host = HostApprovalGrants()
    other_host = HostApprovalGrants()
    with bind_approval_grants(host, "ctx-1", 1):
        assert not _decide(requirement, lineage).permits_effect
        note_workspace_grants((entry,))
        assert _decide(requirement, lineage).permits_effect
        with bind_approval_grants(other_host, "ctx-1", 1):
            assert not _decide(requirement, lineage).permits_effect
        assert _decide(requirement, lineage).permits_effect
    with bind_approval_grants(host, "ctx-1", 1):
        assert _decide(requirement, lineage).permits_effect
    with bind_approval_grants(host, "child", 1):
        assert not _decide(requirement, lineage).permits_effect
    with bind_approval_grants(host, "ctx-1", 2):
        assert not _decide(requirement, lineage).permits_effect
    host.grant("ctx-1", 1, (entry,))
    with bind_approval_grants(host, "ctx-1", 1):
        assert not _decide(requirement, lineage).permits_effect


def test_allow_once_admits_the_one_call_that_takes_it() -> None:
    requirement, target = _leaving_for(EscalationKind.WRITE_OUTSIDE)
    entry = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=target)
    lineage = _lineage(
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
    )
    host = HostApprovalGrants()
    host.grant_once("ctx-1", 1, "card", (entry,))
    with bind_approval_grants(host, "ctx-1", 1):
        assert _decide(requirement, lineage).permits_effect
        # A later check of the same call still reads what it took.
        assert _decide(requirement, lineage).permits_effect
    with bind_approval_grants(host, "ctx-1", 1):
        assert not _decide(requirement, lineage).permits_effect
    # The same answer arriving again does not admit another call.
    host.grant_once("ctx-1", 1, "card", (entry,))
    with bind_approval_grants(host, "ctx-1", 1):
        assert not _decide(requirement, lineage).permits_effect


def test_a_failed_nested_call_restores_the_callers_projection() -> None:
    requirement, target = _leaving_for(EscalationKind.WRITE_OUTSIDE)
    lineage = _lineage(
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
    )
    host = HostApprovalGrants()
    other_host = HostApprovalGrants()
    with bind_approval_grants(host, "ctx-1", 1):
        note_allow_once(
            (AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=target),)
        )
        with pytest.raises(RuntimeError):
            with bind_approval_grants(other_host, "ctx-1", 1):
                assert not _decide(requirement, lineage).permits_effect
                raise RuntimeError("effect failed")
        assert _decide(requirement, lineage).permits_effect
    assert not _decide(requirement, lineage).permits_effect


@pytest.mark.anyio
async def test_concurrent_hosts_do_not_share_temporary_authority() -> None:
    requirement, target = _leaving_for(EscalationKind.WRITE_OUTSIDE)
    lineage = _lineage(
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
    )
    approved = anyio.Event()
    checked = anyio.Event()
    host = HostApprovalGrants()
    other_host = HostApprovalGrants()

    async def allowed_call() -> None:
        with bind_approval_grants(host, "same-context", 1):
            note_allow_once(
                (AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=target),)
            )
            approved.set()
            await checked.wait()
            assert _decide(requirement, lineage).permits_effect

    async def independent_call() -> None:
        await approved.wait()
        with bind_approval_grants(other_host, "same-context", 1):
            assert not _decide(requirement, lineage).permits_effect
            checked.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(allowed_call)
        tasks.start_soon(independent_call)
    assert not _decide(requirement, lineage).permits_effect


def test_an_always_allow_path_covers_a_child_and_a_star_covers_every_target() -> None:
    child = _file(str(_HOME / ".ssh" / "id_rsa"))
    parent = AlwaysAllowEntry(
        kind=EscalationKind.READ_PROTECTED,
        target=str(_HOME / ".ssh"),
        extent=GrantExtent.CONTAINING,
    )
    exact = AlwaysAllowEntry(
        kind=EscalationKind.READ_PROTECTED, target=str(_HOME / ".ssh")
    )
    assert not _decide(child, _lineage(always_allow=(exact,))).permits_effect
    star = AlwaysAllowEntry(kind=EscalationKind.READ_PROTECTED, target="*")
    other = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="*")
    lineage = _lineage(always_allow=(parent,))
    assert _decide(child, lineage).permits_effect
    assert _decide(child, _lineage(always_allow=(star,))).permits_effect
    assert not _decide(child, _lineage(always_allow=(other,))).permits_effect


def test_a_stored_permission_rule_does_not_decide() -> None:
    rule = ObjectPermissionRule(
        id="none",
        object=ContextPermissionObject(instance_id=_INSTANCE, context_id=_ROOT),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_ROOT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    record = _record(_ROOT, None)
    record = record.model_copy(
        update={
            "declarations": record.declarations.model_copy(
                update={"permissions": PermissionConfiguration(rules=(rule,))}
            )
        }
    )
    context_requirement = PermissionRequirement(
        object=ContextPermissionObject(instance_id=_INSTANCE, context_id=_CHILD),
        level=PermissionLevel.READ,
    )
    decision = resolve_context_permissions(
        _lineage(record), (context_requirement,), goal_epoch=0, **_ROOTS
    )
    assert decision.permits_effect
    assert decision.origins == ()


def _leavings() -> tuple[PermissionRequirement, ...]:
    """Both sides of each boundary, for the four kinds that name one."""

    return (
        _file("/srv/notes.txt"),
        _file("/srv/notes.txt", write=True),
        _file(str(_HOME / ".ssh" / "id_rsa")),
        _file(str(_HOME / ".ssh" / "id_rsa"), write=True),
        _file(str(_WORKSPACE / "notes.txt"), write=True),
        _network(),
        _plugin(PermissionLevel.READ),
        _plugin(PermissionLevel.READ_WRITE),
        _shell(ExecutionEnvironmentBoundary.HOST),
        _shell(ExecutionEnvironmentBoundary.SANDBOX),
    )


@pytest.mark.parametrize("level", list(PermissionLevel))
@pytest.mark.parametrize("sandbox", _MODES)
@pytest.mark.parametrize("approval", _POLICIES)
@pytest.mark.parametrize("network", [True, False])
def test_a_rule_that_names_a_leaving_changes_no_decision(
    level: PermissionLevel,
    sandbox: SandboxMode,
    approval: ApprovalPolicy,
    network: bool,
) -> None:
    used = (*_leavings(), *_account_requirement())
    for named in dict.fromkeys(item.object for item in _leavings()):
        rule = ObjectPermissionRule(
            id="leaving",
            object=named,
            level=level,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=_ROOT,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        plain = _record(_ROOT, None)
        without, with_rule = (
            _lineage(record, sandbox=sandbox, approval=approval, network=network)
            for record in (plain, _with_rules(plain, (rule,)))
        )
        for requirement in used:
            assert _decide(requirement, with_rule) == _decide(requirement, without), (
                f"{level} on {named} decides {requirement}"
            )


def test_an_exact_channel_revocation_refuses_that_channel() -> None:
    channel = PermissionRequirement(
        object=ChannelPermissionObject(
            instance_id=_INSTANCE,
            context_id=_ROOT,
            channel_id=ChannelId("operator"),
        ),
        level=PermissionLevel.READ_WRITE,
    )
    record = _record(_ROOT, None)
    assert _decide(channel, _lineage(record)).permits_effect
    revoked = _with_rules(
        record,
        (_object_rule(channel, level=PermissionLevel.NONE, rule_id="channel-none"),),
    )
    denial = _decide(channel, _lineage(revoked, sandbox=SandboxMode.FULL_ACCESS))
    assert denial.denied == (channel,)
    assert denial.allowed == ()
    assert denial.missing == ()
    blanket = _with_rules(
        record,
        (
            ObjectPermissionRule(
                id="everything-none",
                object=AllPermissionObjects(instance_id=_INSTANCE),
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=_ROOT,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            ),
        ),
    )
    assert _decide(
        channel, _lineage(blanket, sandbox=SandboxMode.FULL_ACCESS)
    ).permits_effect


def _account_requirement(
    *, level: PermissionLevel = PermissionLevel.READ_WRITE
) -> tuple[PermissionRequirement, PermissionRequirement]:
    account = MessagingAccountPermissionObject(
        instance_id=_INSTANCE,
        owner=IMProfileOwner.instance(),
        platform="example",
        profile_name="main",
        account_identity="account-one",
        service_identity="https://example.test/send",
    )
    counterpart = PermissionRequirement(
        object=MessagingCounterpartPermissionObject(
            instance_id=_INSTANCE,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="chat-1",
        ),
        level=level,
    )
    return (
        PermissionRequirement(object=account, level=level),
        counterpart,
    )


def _object_rule(
    requirement: PermissionRequirement, *, level: PermissionLevel, rule_id: str
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=rule_id,
        object=requirement.object,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_ROOT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _with_rules(
    record: ContextRecord, rules: tuple[ObjectPermissionRule, ...]
) -> ContextRecord:
    return record.model_copy(
        update={
            "declarations": record.declarations.model_copy(
                update={"permissions": PermissionConfiguration(rules=rules)}
            )
        }
    )


def test_an_account_grant_is_not_a_sandbox_grant() -> None:
    account, counterpart = _account_requirement()
    record = _record(_ROOT, None)
    bare = resolve_context_permissions(
        _lineage(record, sandbox=SandboxMode.FULL_ACCESS),
        (account, counterpart),
        goal_epoch=0,
        granted=(
            AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="*"),
            AlwaysAllowEntry(kind=EscalationKind.SHELL_EXTERNAL, target="*"),
        ),
        **_ROOTS,
    )
    assert bare.missing == (account, counterpart)
    assert bare.allowed == ()
    assert bare.denied == ()
    assert bare.blocks == ()
    assert bare.asks == ()
    granted = _with_rules(
        record,
        (
            _object_rule(account, level=PermissionLevel.READ_WRITE, rule_id="account"),
            _object_rule(
                counterpart, level=PermissionLevel.READ_WRITE, rule_id="counterpart"
            ),
        ),
    )
    authorized = resolve_context_permissions(
        _lineage(
            granted,
            sandbox=SandboxMode.FULL_ACCESS,
            approval=ApprovalPolicy.NEVER,
            always_allow=tuple(
                AlwaysAllowEntry(kind=kind, target="*") for kind in EscalationKind
            ),
        ),
        (account, counterpart),
        goal_epoch=0,
        **_ROOTS,
    )
    assert authorized.allowed == (account, counterpart)
    assert authorized.missing == ()
    assert authorized.asks == ()
    other_account = account.model_copy(
        update={
            "object": account.object.model_copy(
                update={"account_identity": "account-two"}
            )
        }
    )
    unrelated = resolve_context_permissions(
        _lineage(granted, sandbox=SandboxMode.FULL_ACCESS),
        (other_account,),
        goal_epoch=0,
        **_ROOTS,
    )
    assert unrelated.missing == (other_account,)
    assert unrelated.denied == ()
    assert unrelated.allowed == ()
    everything = _with_rules(
        record,
        (
            ObjectPermissionRule(
                id="everything",
                object=AllPermissionObjects(instance_id=_INSTANCE),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=_ROOT,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            ),
        ),
    )
    generic = resolve_context_permissions(
        _lineage(
            everything,
            sandbox=SandboxMode.FULL_ACCESS,
            approval=ApprovalPolicy.NEVER,
            always_allow=tuple(
                AlwaysAllowEntry(kind=kind, target="*") for kind in EscalationKind
            ),
        ),
        (account, counterpart),
        goal_epoch=0,
        **_ROOTS,
    )
    assert generic.missing == (account, counterpart)
    assert generic.denied == ()
    assert generic.allowed == ()
    assert generic.asks == ()
    revoked = _with_rules(
        record,
        (
            _object_rule(account, level=PermissionLevel.NONE, rule_id="account-none"),
            _object_rule(
                counterpart, level=PermissionLevel.NONE, rule_id="counterpart-none"
            ),
        ),
    )
    denial = resolve_context_permissions(
        _lineage(revoked, sandbox=SandboxMode.FULL_ACCESS),
        (account, counterpart),
        goal_epoch=0,
        ownership=(account, counterpart),
        **_ROOTS,
    )
    assert denial.denied == (account, counterpart)
    assert denial.allowed == ()
    assert denial.missing == ()
    assert {block.rule_id for block in denial.blocks} == {
        "account-none",
        "counterpart-none",
    }
    removed = resolve_context_permissions(
        _lineage(record, sandbox=SandboxMode.WORKSPACE_WRITE),
        (account, counterpart),
        goal_epoch=0,
        **_ROOTS,
    )
    assert removed.missing == (account, counterpart)
    assert removed.denied == ()
    established = resolve_context_permissions(
        _lineage(record, approval=ApprovalPolicy.ON_REQUEST),
        (counterpart,),
        goal_epoch=0,
        ownership=(counterpart,),
        **_ROOTS,
    )
    assert established.allowed == (counterpart,)
    assert established.missing == ()
    assert established.asks == ()


def test_a_context_cannot_override_the_host_pair() -> None:
    record = _record(
        _ROOT,
        None,
        settings=ExecutionSettings(
            sandbox=SandboxMode.FULL_ACCESS,
            approval=ApprovalPolicy.NEVER,
            network=False,
            user_timezone="UTC",
        ),
    )
    resolved = resolve_context(
        _lineage(record),
        defaults=ExecutionSettings(
            sandbox=SandboxMode.WORKSPACE_WRITE,
            approval=ApprovalPolicy.ON_REQUEST,
            network=True,
        ),
    )
    assert resolved.settings.sandbox is SandboxMode.WORKSPACE_WRITE
    assert resolved.settings.approval is ApprovalPolicy.ON_REQUEST
    assert resolved.settings.network is True
    assert resolved.settings.user_timezone == "UTC"


def test_an_explicit_instance_field_wins_over_the_config_default() -> None:
    state = InstanceSettingsState(
        sandbox=SandboxMode.READ_ONLY,
        approval=ApprovalPolicy.NEVER,
        network=False,
        explicit_fields=(InstanceSettingField.SANDBOX,),
    )
    resolved = instance_execution_settings_with_origin(
        state,
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
        network=True,
    )
    assert resolved.values.sandbox is SandboxMode.READ_ONLY
    assert resolved.values.approval is ApprovalPolicy.ON_REQUEST
    assert resolved.values.network is True
    assert resolved.origin["sandbox"] is OwnerScopeKind.INSTANCE
    assert resolved.origin["approval"] is None
    assert resolved.origin["network"] is None


def _leaving_for(kind: EscalationKind) -> tuple[PermissionRequirement, str]:
    if kind is EscalationKind.WRITE_OUTSIDE:
        path = "/srv/notes.txt"
        return _file(path, write=True), path
    if kind is EscalationKind.READ_PROTECTED:
        path = str(_PRIVATE / "api-token")
        return _file(path), path
    if kind is EscalationKind.SHELL_EXTERNAL:
        return _shell(ExecutionEnvironmentBoundary.HOST), "host"
    if kind is EscalationKind.PLUGIN_CHANGE:
        return _plugin(PermissionLevel.READ_WRITE), "sample.plugin"
    return _network(), "example.com:443"


@pytest.mark.parametrize(
    ("sandbox_mode", "access_level", "permissions", "sandbox", "approval"),
    (
        (
            "dangerous_skip",
            "read_only",
            "off",
            SandboxMode.FULL_ACCESS,
            ApprovalPolicy.NEVER,
        ),
        ("dangerous_skip", None, None, SandboxMode.FULL_ACCESS, ApprovalPolicy.NEVER),
        (
            "unsandboxed",
            "read_only",
            "preview",
            SandboxMode.FULL_ACCESS,
            ApprovalPolicy.ON_REQUEST,
        ),
        (
            "unsandboxed",
            "full",
            "off",
            SandboxMode.FULL_ACCESS,
            ApprovalPolicy.ON_REQUEST,
        ),
        ("auto", "read_only", "off", SandboxMode.READ_ONLY, ApprovalPolicy.ON_REQUEST),
        (
            "auto",
            "standard",
            "preview",
            SandboxMode.WORKSPACE_WRITE,
            ApprovalPolicy.ON_REQUEST,
        ),
        ("auto", "full", "off", SandboxMode.FULL_ACCESS, ApprovalPolicy.ON_REQUEST),
        (
            "managed_process",
            "read_only",
            "preview",
            SandboxMode.READ_ONLY,
            ApprovalPolicy.ON_REQUEST,
        ),
        (
            "managed_process",
            "standard",
            "off",
            SandboxMode.WORKSPACE_WRITE,
            ApprovalPolicy.ON_REQUEST,
        ),
        (
            "managed_process",
            "full",
            "off",
            SandboxMode.FULL_ACCESS,
            ApprovalPolicy.ON_REQUEST,
        ),
        (None, "read_only", "off", SandboxMode.READ_ONLY, ApprovalPolicy.ON_REQUEST),
        (
            None,
            "standard",
            "preview",
            SandboxMode.WORKSPACE_WRITE,
            ApprovalPolicy.ON_REQUEST,
        ),
        (None, "full", None, SandboxMode.FULL_ACCESS, ApprovalPolicy.ON_REQUEST),
        (None, None, "off", SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ON_REQUEST),
        (None, None, "preview", SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ON_REQUEST),
        ("auto", None, None, SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ON_REQUEST),
    ),
)
def test_every_removed_control_maps_once(
    sandbox_mode: str | None,
    access_level: str | None,
    permissions: str | None,
    sandbox: SandboxMode,
    approval: ApprovalPolicy,
) -> None:
    assert map_legacy_controls(
        sandbox_mode=sandbox_mode,
        access_level=access_level,
        permissions=permissions,
    ) == (sandbox, approval)


@pytest.mark.parametrize(
    "payload",
    (
        {"sandbox_mode": "banana"},
        {"access_level": "banana"},
        {"permissions": "ask"},
    ),
)
def test_an_unknown_removed_control_is_refused(payload: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        InstanceSettingsState.model_validate(payload)


def test_instance_migration_emits_one_notice_and_keeps_a_notice_already_stored() -> (
    None
):
    migrated = InstanceSettingsState.model_validate(
        {
            "sandbox_mode": "dangerous_skip",
            "access_level": "read_only",
            "permissions": "preview",
            "explicit_fields": ["sandbox_mode", "access_level", "seed"],
        }
    )
    assert migrated.sandbox is SandboxMode.FULL_ACCESS
    assert migrated.approval is ApprovalPolicy.NEVER
    assert migrated.network is True
    assert migrated.security_migration_notice == MIGRATION_NOTICE
    assert migrated.explicit_fields == (
        InstanceSettingField.APPROVAL,
        InstanceSettingField.SANDBOX,
        InstanceSettingField.SEED,
    )
    kept = InstanceSettingsState.model_validate(
        {"sandbox_mode": "auto", "security_migration_notice": "already told"}
    )
    assert kept.security_migration_notice == "already told"
    permissions_only = InstanceSettingsState.model_validate({"permissions": "off"})
    assert permissions_only.approval is ApprovalPolicy.ON_REQUEST
    assert permissions_only.security_migration_notice is None
    assert permissions_only.explicit_fields == ()
    fresh = InstanceSettingsState()
    assert fresh.security_migration_notice is None
    assert fresh.sandbox is SandboxMode.WORKSPACE_WRITE


def test_execution_settings_migrate_without_a_notice_or_an_invented_network() -> None:
    migrated = ExecutionSettings.model_validate(
        {"sandbox_mode": "unsandboxed", "access_level": "read_only"}
    )
    assert migrated.sandbox is SandboxMode.FULL_ACCESS
    assert migrated.approval is ApprovalPolicy.ON_REQUEST
    assert migrated.network is None
    assert not hasattr(migrated, "security_migration_notice")
    narrowed = ExecutionSettings.model_validate(
        {"sandbox_mode": "managed_process", "access_level": "read_only"}
    )
    assert narrowed.sandbox is SandboxMode.READ_ONLY
    assert narrowed.approval is ApprovalPolicy.ON_REQUEST


def test_stored_rules_that_name_a_leaving_become_always_allow_entries() -> None:
    def rule(object_, level: PermissionLevel, name: str) -> ObjectPermissionRule:
        return ObjectPermissionRule(
            id=name,
            object=object_,
            level=level,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=_ROOT,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )

    ssh = str(_HOME / ".ssh" / "id_rsa")
    entries = always_allow_from_rules(
        (
            rule(
                FilesystemPermissionObject(
                    instance_id=_INSTANCE,
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=ssh,
                ),
                PermissionLevel.READ,
                "ssh-read",
            ),
            rule(
                FilesystemPermissionObject(
                    instance_id=_INSTANCE,
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path="/srv/notes.txt",
                ),
                PermissionLevel.READ,
                "ordinary-read",
            ),
            rule(
                FilesystemPermissionObject(
                    instance_id=_INSTANCE,
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path="/srv/notes.txt",
                ),
                PermissionLevel.READ_WRITE,
                "outside-write",
            ),
            rule(
                ContextPermissionObject(instance_id=_INSTANCE, context_id=_ROOT),
                PermissionLevel.NONE,
                "denial",
            ),
            rule(
                AllPermissionObjects(instance_id=_INSTANCE),
                PermissionLevel.READ_WRITE,
                "everything",
            ),
        ),
        home=_HOME,
        instance_private_root=_PRIVATE,
    )
    assert AlwaysAllowEntry(kind=EscalationKind.READ_PROTECTED, target=ssh) in entries
    assert (
        AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/notes.txt")
        in entries
    )
    assert all(
        entry.target != "/srv/notes.txt" or entry.kind is EscalationKind.WRITE_OUTSIDE
        for entry in entries
    )
    assert not any(
        entry.kind is EscalationKind.READ_PROTECTED and entry.target == "/srv/notes.txt"
        for entry in entries
    )
    assert all(
        AlwaysAllowEntry(kind=kind, target="*") in entries for kind in EscalationKind
    )


@pytest.mark.parametrize("permissions", ("off", "preview"))
def test_security_config_permissions_become_on_request(permissions: str) -> None:
    config = SecurityConfig.model_validate({"permissions": permissions})
    assert config.sandbox is SandboxMode.WORKSPACE_WRITE
    assert config.approval is ApprovalPolicy.ON_REQUEST
    assert config.network is True
    assert config.migrated_permissions is True
    fresh = SecurityConfig()
    assert fresh.migrated_permissions is False


@pytest.mark.parametrize("sandbox", _MODES)
@pytest.mark.parametrize("approval", _POLICIES)
def test_a_proven_protected_read_alias_keeps_its_own_leaving(
    sandbox: SandboxMode,
    approval: ApprovalPolicy,
) -> None:
    canonical = _file("/srv/ordinary/marker.txt")
    alias = _file(str(_HOME / ".ssh" / "marker.txt")).object
    assert isinstance(alias, FilesystemPermissionObject)
    decision = resolve_context_permissions(
        _lineage(sandbox=sandbox, approval=approval),
        (canonical,),
        goal_epoch=0,
        refusal_aliases=((canonical, (alias,)),),
        **_ROOTS,
    )
    if sandbox is SandboxMode.FULL_ACCESS:
        assert decision.allowed == (canonical,)
    elif approval is ApprovalPolicy.NEVER:
        assert decision.denied == (canonical,)
        assert decision.asks == ()
    else:
        assert decision.missing == (canonical,)
        assert decision.asks == (
            AlwaysAllowEntry(kind=EscalationKind.READ_PROTECTED, target=alias.path),
        )


@pytest.mark.parametrize("covered", [False, True])
def test_a_protected_read_alias_uses_only_a_covering_protected_grant(
    covered: bool,
) -> None:
    canonical = _file("/srv/ordinary/marker.txt")
    alias = _file(str(_HOME / ".ssh" / "marker.txt")).object
    assert isinstance(alias, FilesystemPermissionObject)
    allow = AlwaysAllowEntry(
        kind=EscalationKind.READ_PROTECTED,
        target=str(_HOME / (".ssh" if covered else ".aws")),
        extent=GrantExtent.CONTAINING,
    )
    decision = resolve_context_permissions(
        _lineage(always_allow=(allow,)),
        (canonical,),
        goal_epoch=0,
        refusal_aliases=((canonical, (alias,)),),
        **_ROOTS,
    )
    assert decision.permits_effect is covered
    assert decision.allowed == ((canonical,) if covered else ())
    assert decision.missing == (() if covered else (canonical,))


@pytest.mark.parametrize("approval", _POLICIES)
def test_host_proved_resolved_read_roots_share_the_existing_protected_policy(
    approval: ApprovalPolicy,
) -> None:
    canonical = _file("/srv/protected/marker.txt")
    lineage = _lineage(approval=approval).model_copy(
        update={"protected_read_roots": (str(_HOME / ".ssh"), "/srv/protected")}
    )
    decision = resolve_context_permissions(
        lineage, (canonical,), goal_epoch=0, **_ROOTS
    )
    if approval is ApprovalPolicy.NEVER:
        assert decision.denied == (canonical,)
    else:
        assert decision.missing == (canonical,)
        assert decision.asks == (
            AlwaysAllowEntry(
                kind=EscalationKind.READ_PROTECTED, target="/srv/protected/marker.txt"
            ),
        )
        granted = lineage.model_copy(update={"always_allow": decision.asks})
        assert resolve_context_permissions(
            granted, (canonical,), goal_epoch=0, **_ROOTS
        ).permits_effect
    # These Host facts classify reads only; existing write geometry still decides.
    write = _file("/srv/protected/marker.txt", write=True)
    write_decision = resolve_context_permissions(
        lineage, (write,), goal_epoch=0, **_ROOTS
    )
    assert write_decision.writable_roots_only is (approval is ApprovalPolicy.NEVER)
    assert write_decision.asks == (
        ()
        if approval is ApprovalPolicy.NEVER
        else (
            AlwaysAllowEntry(
                kind=EscalationKind.WRITE_OUTSIDE, target="/srv/protected/marker.txt"
            ),
        )
    )


@pytest.mark.parametrize(
    ("path", "owner", "owned", "allowed"),
    (
        ("/agent/report.json", _ROOT, True, True),
        ("/agent/report.json", _ROOT, False, False),
        ("/agent/report.json", _CHILD, True, False),
        ("/workspace/report.json", _ROOT, True, False),
        ("/agent-other/report.json", _ROOT, True, False),
    ),
)
def test_read_only_writes_only_its_proven_canonical_agent_directory(
    path: str, owner: ContextId, owned: bool, allowed: bool
) -> None:
    target = _file(path, write=True, namespace=FilesystemNamespace.TASK, owner=owner)
    root = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.TASK,
            owner_context_id=owner,
            path="/workspace" if path.startswith("/workspace/") else "/agent",
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ_WRITE,
    )
    decision = _decide(
        target,
        _lineage(sandbox=SandboxMode.READ_ONLY),
        ownership=(root,) if owned else (),
    )
    assert decision.permits_effect is allowed
    assert decision.missing == (() if allowed else (target,))


def _command(
    *argv: str,
    cwd: str = "/srv/repo",
    elevated: bool = False,
    stdin: str | None = None,
) -> PermissionRequirement:
    return PermissionRequirement(
        object=ExecutionEnvironmentPermissionObject(
            instance_id=_INSTANCE,
            context_id=_ROOT,
            boundary=ExecutionEnvironmentBoundary.ELEVATED
            if elevated
            else ExecutionEnvironmentBoundary.HOST,
            principal_identity="operator",
            argv=argv,
            cwd=cwd,
            input_digest=None if stdin is None else stdin_digest(stdin),
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _asked(requirement: PermissionRequirement) -> AlwaysAllowEntry:
    (item,) = _decide(requirement, _lineage()).asks
    return item


def test_a_command_grant_names_that_command_not_every_external_one() -> None:
    status = _command("git", "status", "--short")
    granted = _lineage(always_allow=(_asked(status),))
    assert _decide(status, granted).permits_effect
    assert not _decide(_command("git", "push"), granted).permits_effect
    assert not _decide(
        _command("git", "status", "--short", cwd="/srv/other"), granted
    ).permits_effect


def test_an_argv_prefix_matches_whole_arguments_in_its_directory() -> None:
    prefix = AlwaysAllowEntry(
        kind=EscalationKind.SHELL_EXTERNAL,
        target="git status *",
        extent=GrantExtent.CONTAINING,
        command=CommandSelector(argv=("git", "status"), cwd="/srv/repo"),
    )
    granted = _lineage(always_allow=(prefix,))
    assert _decide(_command("git", "status"), granted).permits_effect
    assert _decide(_command("git", "status", "--short"), granted).permits_effect
    assert not _decide(_command("git", "statusx"), granted).permits_effect
    assert not _decide(_command("git"), granted).permits_effect
    assert not _decide(
        _command("git", "status", cwd="/srv/other"), granted
    ).permits_effect
    assert not _decide(_command("git", "status", elevated=True), granted).permits_effect


def test_a_folder_grant_matches_whole_path_components() -> None:
    folder = AlwaysAllowEntry(
        kind=EscalationKind.WRITE_OUTSIDE,
        target="/srv/notes",
        extent=GrantExtent.CONTAINING,
    )
    granted = _lineage(always_allow=(folder,))
    assert _decide(_file("/srv/notes/a/b.md", write=True), granted).permits_effect
    assert not _decide(_file("/srv/notes-old/b.md", write=True), granted).permits_effect


def test_a_host_grant_covers_every_port_of_that_host_only() -> None:
    host = AlwaysAllowEntry(
        kind=EscalationKind.NETWORK, target="example.com", extent=GrantExtent.CONTAINING
    )
    granted = _lineage(network=False, always_allow=(host,))
    assert _decide(_network(), granted).permits_effect
    other = _network().model_copy(
        update={"object": _network().object.model_copy(update={"host": "example.org"})}
    )
    assert not _decide(other, granted).permits_effect


def test_a_root_command_is_granted_only_exactly() -> None:
    with pytest.raises(ValueError):
        AlwaysAllowEntry(
            kind=EscalationKind.SHELL_EXTERNAL,
            target="brew *",
            extent=GrantExtent.CONTAINING,
            command=CommandSelector(argv=("brew",), cwd="/srv/repo", elevated=True),
        )
    root = _command("brew", "install", "ffmpeg", elevated=True)
    assert grant_scope_options(_lineage(), (_asked(root),), home=Path(_HOME)) == ()


def test_offered_scopes_widen_to_folders_hosts_and_argv_prefixes(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    target = home / "notes" / "2026" / "a.md"
    target.parent.mkdir(parents=True)
    (home / ".ssh").mkdir()
    write = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=str(target))
    folders = grant_scope_options(_lineage(), (write,), home=home)
    assert [option.target for option in folders] == [
        str(home / "notes" / "2026"),
        str(home / "notes"),
    ]
    assert all(option.extent is GrantExtent.CONTAINING for option in folders)
    (host,) = grant_scope_options(
        _lineage(), (_decide(_network(), _lineage(network=False)).asks[0],), home=home
    )
    assert host.target == "example.com"
    commands = grant_scope_options(
        _lineage(), (_asked(_command("git", "status", "--short")),), home=home
    )
    assert [option.command.argv for option in commands if option.command] == [
        ("git", "status", "--short"),
        ("git", "status"),
    ]


def test_a_task_grant_of_one_piped_script_does_not_cover_another() -> None:
    first = _command("bash", stdin="echo first\n")
    second = _command("bash", stdin="rm -rf ~/notes\n")
    lineage = _lineage()
    host = HostApprovalGrants()
    with bind_approval_grants(host, "ctx-1", 1):
        assert not _decide(first, lineage).permits_effect
        note_workspace_grants((_asked(first),))
        assert _decide(first, lineage).permits_effect
        assert _decide(_command("bash", stdin="echo first\n"), lineage).permits_effect
        refused = _decide(second, lineage)
        assert not refused.permits_effect
        assert refused.asks == (_asked(second),)
        assert not _decide(_command("bash"), lineage).permits_effect


def test_a_command_item_names_its_standard_input() -> None:
    item = _asked(_command("bash", stdin="echo first\n"))
    assert item.command is not None
    assert item.command.input_digest == stdin_digest("echo first\n")
    assert item.target.startswith("bash < stdin sha256:")
    assert _asked(_command("bash", stdin="echo other\n")) != item


@pytest.mark.parametrize(
    "argv",
    [
        ("bash",),
        ("bash", "-lc", "make test"),
        ("/bin/sh", "deploy.sh"),
        ("python3.12", "-c", "print(1)"),
        ("node", "build.js"),
        ("claude", "-p", "fix the tests"),
        ("env", "FOO=1", "make"),
        ("npm", "run", "build"),
        ("uv", "run", "pytest"),
    ],
)
def test_a_program_that_runs_any_code_never_widens(argv: tuple[str, ...]) -> None:
    assert command_runs_any_code(argv)
    item = _asked(_command(*argv, stdin="echo hi\n"))
    assert grant_scope_options(_lineage(), (item,), home=Path(_HOME)) == ()


def test_a_prefix_needs_two_words_and_ignores_standard_input() -> None:
    assert not command_runs_any_code(("git", "apply"))
    item = _asked(_command("git", "apply", "--check", stdin="diff --git a b\n"))
    options = grant_scope_options(_lineage(), (item,), home=Path(_HOME))
    assert [option.command.argv for option in options if option.command] == [
        ("git", "apply", "--check"),
        ("git", "apply"),
    ]
    assert all(
        option.command is not None and option.command.input_digest is None
        for option in options
    )
    assert (
        grant_scope_options(_lineage(), (_asked(_command("make")),), home=Path(_HOME))
        == ()
    )


def test_allow_once_holds_for_the_step_that_took_it() -> None:
    requirement, target = _leaving_for(EscalationKind.WRITE_OUTSIDE)
    entry = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=target)
    lineage = _lineage()
    host = HostApprovalGrants()
    host.grant_once("ctx-1", 1, "card", (entry,))
    with bind_approval_grants(host, "ctx-1", 1, step="step-1"):
        assert _decide(requirement, lineage).permits_effect
    # A file write's later call of the same Step still reads it.
    with bind_approval_grants(host, "ctx-1", 1, step="step-1"):
        assert _decide(requirement, lineage).permits_effect
    with bind_approval_grants(host, "ctx-1", 1, step="step-2"):
        assert not _decide(requirement, lineage).permits_effect


def test_a_registration_takes_the_allow_once_its_watch_records() -> None:
    requirement, target = _leaving_for(EscalationKind.READ_PROTECTED)
    entry = AlwaysAllowEntry(kind=EscalationKind.READ_PROTECTED, target=target)
    lineage = _lineage()
    host = HostApprovalGrants()
    host.grant_once("ctx-1", 1, "card", (entry,))
    with bind_approval_grants(
        host, "ctx-1", 1, step="step-1", registers_subscription=True
    ):
        assert _decide(requirement, lineage).permits_effect
        # The watch it registers records exactly what the call took.
        assert registration_allow_once() == (entry,)
    # Nothing else reads it: not a later Step, nor a call that registers nothing.
    with bind_approval_grants(host, "ctx-1", 1, step="step-2"):
        assert not _decide(requirement, lineage).permits_effect
        assert registration_allow_once() == ()


def test_allow_once_answered_on_a_scheduled_commands_card_covers_one_firing() -> None:
    requirement, target = _leaving_for(EscalationKind.WRITE_OUTSIDE)
    entry = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target=target)
    lineage = _lineage()
    host = HostApprovalGrants()
    record_answer_grants(
        host, "ctx-1", 1, message_id="card", once=True, entries=(entry,)
    )

    def fire() -> bool:
        with bind_approval_grants(host, "ctx-1", 1):
            return _decide(requirement, lineage).permits_effect

    # The firing that asked takes it; the next firing asks again.
    assert fire()
    assert not fire()
