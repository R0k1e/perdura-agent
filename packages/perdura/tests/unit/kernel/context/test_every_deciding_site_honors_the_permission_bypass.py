"""Stored object rules are not a permission bypass at the native boundary.

An in-sandbox file, network, environment, or context requirement is allowed.
full-access releases filesystem isolation and does not grant plugin install,
an external shell, or network while the network switch is off. An unavailable
OS sandbox keeps the confined boundary: the run continues and isolation stays.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from helpers.permission_call import check_call_permissions
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ContextPermissionObject,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionDeniedError,
    PermissionLevel,
    PermissionObject,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PluginBindingPermissionObject,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId

# The sandbox temporary root is writable in every sandbox mode; the other
# file lies outside every writable root, so only full-access writes it.
_IN_SANDBOX_FILE = Path(SANDBOX_TEMPORARY_DIRECTORY) / "perdura-fixture" / "report.md"
_OUTSIDE_SANDBOX_FILE = Path("/srv/perdura-outside/report.md")


def _target(
    kind: str, owner: ContextId, file: Path = _IN_SANDBOX_FILE
) -> PermissionObject:
    if kind == "file":
        return FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(file),
        )
    if kind == "network":
        return NetworkEndpointPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            host="example.test",
            port=443,
        )
    if kind == "environment":
        return ExecutionEnvironmentPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=owner,
            boundary=ExecutionEnvironmentBoundary.SANDBOX,
            principal_identity="context-principal",
        )
    return ContextPermissionObject(instance_id=LOCAL_INSTANCE_ID, context_id=owner)


def _rule(owner, target, level, identity: str) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=identity,
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=owner,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        yield held
    finally:
        await held.close()


async def _calling(context: LivedContext) -> NativeOperationRecord:
    return await context.calls(
        await context.runs("code"),
        "file.write",
        {},
        phase=OperationPhase.REQUEST_COMMITTED,
    )


async def _messages(context: LivedContext) -> tuple[PostedCommunicationMessage, ...]:
    return await context.store.read(lambda rows: tuple(rows.all(MESSAGE)))


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ("file", "network", "environment", "context"))
@pytest.mark.parametrize("owned", (False, True))
async def test_stored_rules_do_not_decide_an_in_sandbox_requirement(
    context: LivedContext, kind: str, owned: bool
) -> None:
    owner = context.store.context_id
    target = _target(kind, owner)
    requirement = PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE)
    await context.permits(
        _rule(
            owner,
            AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
            PermissionLevel.READ_WRITE,
            "all-rw",
        ),
        _rule(owner, target, PermissionLevel.NONE, "target-none"),
    )
    call = await _calling(context)
    messages_before = await _messages(context)
    await check_call_permissions(
        context,
        call,
        requirement,
        ownership=(requirement,) if owned else (),
    )
    assert await _messages(context) == messages_before


@pytest.mark.anyio
async def test_full_access_does_not_grant_plugin_shell_or_network_off(
    context: LivedContext,
) -> None:
    owner = context.store.context_id
    plugin = PermissionRequirement(
        object=PluginBindingPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=owner,
            package_name="weather",
        ),
        level=PermissionLevel.READ_WRITE,
    )
    external = PermissionRequirement(
        object=ExecutionEnvironmentPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=owner,
            boundary=ExecutionEnvironmentBoundary.HOST,
            principal_identity="context-principal",
        ),
        level=PermissionLevel.READ_WRITE,
    )
    network = PermissionRequirement(
        object=_target("network", owner), level=PermissionLevel.READ
    )
    call = await _calling(context)
    messages_before = await _messages(context)

    async def needs(requirement: PermissionRequirement) -> None:
        await check_call_permissions(
            context,
            call,
            requirement,
            sandbox=SandboxMode.FULL_ACCESS,
            approval=ApprovalPolicy.NEVER,
            network=False,
        )

    for requirement in (plugin, external, network):
        with pytest.raises(PermissionDeniedError) as refused:
            await needs(requirement)
        assert refused.value.requirements == (requirement,)
    await needs(
        PermissionRequirement(
            object=_target("file", owner, _OUTSIDE_SANDBOX_FILE),
            level=PermissionLevel.READ_WRITE,
        )
    )
    explanations = [
        item.content.request
        for item in await _messages(context)
        if item not in messages_before
        and isinstance(item.content, InteractionRequestContent)
    ]
    assert len(explanations) == 3
    assert all(not request.waits_for_decision for request in explanations)
    assert tuple(
        request.permissions[0].requirements[0] for request in explanations
    ) == (plugin, external, network)


def test_an_unavailable_sandbox_continues_and_full_access_is_the_release() -> None:
    unavailable = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
        degradation=ProcessBoundaryDegradation(
            code=ProcessBoundaryDegradationCode.SEATBELT_PROBE_FAILED,
            detail="No system sandbox. Perdura's own write-scope checks remain.",
        ),
    )
    continued = resolve_boundary_for_mode(unavailable, SandboxMode.WORKSPACE_WRITE)
    assert continued.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert continued.mode is SandboxMode.WORKSPACE_WRITE
    assert not continued.isolation_released
    assert continued.degradation is not None
    released = resolve_boundary_for_mode(unavailable, SandboxMode.FULL_ACCESS)
    assert released.isolation_released
    assert released.mode is SandboxMode.FULL_ACCESS
    assert ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION not in released.guarantees
