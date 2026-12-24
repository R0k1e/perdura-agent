"""Running code ends only for a change that takes back what its process holds."""

import pytest
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    PluginName,
    SecretBindingId,
    SecretName,
    SecretRevision,
)

pytestmark = pytest.mark.contract_family("runtime.execution")

_INSTANCE = InstanceId("instance-review")
_ROOT = ContextId("a" * 32)
_LEAF = ContextId("b" * 32)
_SHELL = AlwaysAllowEntry(kind=EscalationKind.SHELL_EXTERNAL, target="git")
_FOLDER = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/reports")
_HOST = AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="billing.example:443")


def _account(name: str) -> MessagingAccountPermissionObject:
    return MessagingAccountPermissionObject(
        instance_id=_INSTANCE,
        owner=IMProfileOwner.instance(),
        platform="feishu",
        profile_name=name,
        account_identity=name,
        service_identity="https://open.feishu.cn",
    )


def _rule(
    level: PermissionLevel,
    *,
    account: str = "sales",
    lifetime: PermissionRuleLifetime = PermissionRuleLifetime.CONTINUING,
    identity: str = "rule",
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=identity,
        object=_account(account),
        level=level,
        lifetime=lifetime,
        owner_context_id=_LEAF,
        goal_epoch=1 if lifetime is PermissionRuleLifetime.TASK else None,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _secret(
    name: str, *, identity: str = "first", revision: str = "1" * 32
) -> InstanceSecretBinding:
    return InstanceSecretBinding(
        name=SecretName(name),
        binding_identity=SecretBindingId(identity),
        revision=SecretRevision(revision),
    )


def _policy(
    leaf: ContextDeclarations | None = None,
    *,
    root: ContextDeclarations | None = None,
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    network: bool = True,
    always_allow: tuple[AlwaysAllowEntry, ...] = (),
    granted: tuple[AlwaysAllowEntry, ...] = (),
    title: str = "Sales",
) -> CurrentFilePolicy:
    parent = ContextRecord(
        context_id=_ROOT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Personal",
        instructions="",
        declarations=root or ContextDeclarations(),
    )
    child = ContextRecord(
        context_id=_LEAF,
        parent_context_id=_ROOT,
        layer=AgentRole.WORKSPACE,
        title=title,
        instructions="",
        declarations=leaf or ContextDeclarations(),
    )
    return CurrentFilePolicy(
        instance_id=_INSTANCE,
        context_id=_LEAF,
        goal_epoch=child.permission_goal_epoch,
        lineage=ContextLineage(
            nodes=(parent, child),
            sandbox=sandbox,
            approval=approval,
            network=network,
            always_allow=always_allow,
        ),
        granted=granted,
    )


def _rules(*rules: ObjectPermissionRule) -> ContextDeclarations:
    return ContextDeclarations(permissions=PermissionConfiguration(rules=rules))


def _secrets(*secrets: InstanceSecretBinding) -> ContextDeclarations:
    return ContextDeclarations(secret_bindings=secrets)


_READ = _rule(PermissionLevel.READ)
_WRITE = _rule(PermissionLevel.READ_WRITE)
_NONE = _rule(PermissionLevel.NONE)
_TO_HOST = _WRITE.model_copy(
    update={
        "object": NetworkEndpointPermissionObject(
            instance_id=_INSTANCE,
            namespace=NetworkNamespace.TASK,
            host="billing.example",
            port=443,
        )
    }
)
_NO_HOST = _TO_HOST.model_copy(update={"level": PermissionLevel.NONE})


@pytest.mark.parametrize(
    ("narrow", "wide"),
    [
        pytest.param(
            _policy(sandbox=SandboxMode.READ_ONLY), _policy(), id="process-isolation"
        ),
        pytest.param(_policy(network=False), _policy(), id="network"),
        pytest.param(_policy(), _policy(always_allow=(_HOST,)), id="destination"),
        pytest.param(_policy(), _policy(granted=(_FOLDER,)), id="workspace-grant"),
        pytest.param(_policy(_rules(_NO_HOST)), _policy(), id="endpoint-blocked"),
        pytest.param(_policy(), _policy(_rules(_TO_HOST)), id="endpoint-granted"),
    ],
)
def test_one_change_is_wider_in_one_direction_only(
    narrow: CurrentFilePolicy, wide: CurrentFilePolicy
) -> None:
    assert wide.keeps_authority_of(narrow)
    assert not narrow.keeps_authority_of(wide)


@pytest.mark.parametrize(
    ("earlier", "later"),
    [
        pytest.param(
            _policy(sandbox=SandboxMode.READ_ONLY),
            _policy(network=False),
            id="isolation-wider-network-closed",
        ),
        pytest.param(
            _policy(always_allow=(_FOLDER,)),
            _policy(always_allow=(_HOST,)),
            id="one-destination-for-another",
        ),
        pytest.param(
            _policy(_rules(_TO_HOST)),
            _policy(_rules(_WRITE)),
            id="account-granted-endpoint-revoked",
        ),
    ],
)
def test_a_mixed_change_does_not_keep_what_the_process_holds(
    earlier: CurrentFilePolicy, later: CurrentFilePolicy
) -> None:
    assert not later.keeps_authority_of(earlier)


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param(_policy(title="Sales 2026"), id="title"),
        pytest.param(
            _policy(
                ContextDeclarations(settings=ExecutionSettings(user_timezone="UTC"))
            ),
            id="time-zone",
        ),
        pytest.param(_policy(approval=ApprovalPolicy.NEVER), id="approval-policy"),
        pytest.param(_policy(always_allow=(_SHELL,)), id="host-run-command"),
        pytest.param(_policy(_rules(_READ)), id="account"),
        pytest.param(_policy(_rules(_NONE)), id="account-blocked"),
        pytest.param(_policy(_secrets(_secret("TOKEN"))), id="secret"),
        pytest.param(
            _policy(ContextDeclarations(disabled_secrets=(SecretName("TOKEN"),))),
            id="secret-disabled",
        ),
        pytest.param(
            _policy(ContextDeclarations(disabled_plugins=(PluginName("web"),))),
            id="plugin-disabled",
        ),
    ],
)
def test_what_the_host_checks_at_each_call_ends_no_code(
    changed: CurrentFilePolicy,
) -> None:
    assert changed.keeps_authority_of(_policy())
    assert _policy().keeps_authority_of(changed)


__all__: list[str] = []
