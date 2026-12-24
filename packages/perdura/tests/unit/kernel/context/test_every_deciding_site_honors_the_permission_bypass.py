"""Stored object rules are not a permission bypass at the native boundary.

An in-sandbox file, network, environment, or context requirement is allowed.
full-access releases filesystem isolation and does not grant plugin install,
an external shell, or network while the network switch is off. An unavailable
OS sandbox keeps the confined boundary: the run continues and isolation stays.
"""

from pathlib import Path

import pytest
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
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
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ContextPermissionObject,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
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
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import OperationId

# The sandbox temporary root is writable in every sandbox mode; the other
# file lies outside every writable root, so only full-access writes it.
_IN_SANDBOX_FILE = Path(SANDBOX_TEMPORARY_DIRECTORY) / "perdura-fixture" / "report.md"
_OUTSIDE_SANDBOX_FILE = Path("/srv/perdura-outside/report.md")


def _target(
    kind: str, boundary: NativeRunOperationBoundary, file: Path = _IN_SANDBOX_FILE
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
            context_id=boundary.state.record.context_id,
            boundary=ExecutionEnvironmentBoundary.SANDBOX,
            principal_identity="context-principal",
        )
    return ContextPermissionObject(
        instance_id=LOCAL_INSTANCE_ID, context_id=boundary.state.record.context_id
    )


def _set_rules(
    boundary: NativeRunOperationBoundary, *rules: ObjectPermissionRule
) -> None:
    record = boundary.state.record
    boundary.state = boundary.state.model_copy(
        update={
            "record": record.model_copy(
                update={
                    "declarations": record.declarations.model_copy(
                        update={"permissions": PermissionConfiguration(rules=rules)}
                    )
                }
            )
        }
    )


def _set_execution(boundary: NativeRunOperationBoundary, **settings: object) -> None:
    run = boundary.state.runs[-1]
    configuration = run.configuration.model_copy(
        update={"settings": run.configuration.settings.model_copy(update=settings)}
    )
    boundary.state = boundary.state.with_execution(
        run.model_copy(update={"configuration": configuration})
    )


def _rule(owner, target, level, identity: str) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=identity,
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=owner,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ("file", "network", "environment", "context"))
@pytest.mark.parametrize("owned", (False, True))
async def test_stored_rules_do_not_decide_an_in_sandbox_requirement(
    tmp_path: Path, kind: str, owned: bool
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    target = _target(kind, boundary)
    requirement = PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE)
    owner = boundary.state.record.context_id
    _set_rules(
        boundary,
        _rule(
            owner,
            AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
            PermissionLevel.READ_WRITE,
            "all-rw",
        ),
        _rule(owner, target, PermissionLevel.NONE, "target-none"),
    )
    messages_before = boundary.state.communication.all_messages()
    await boundary.executor(
        "fixture.effect", {}, operation_id=OperationId("allowed")
    ).require_permissions(
        (requirement,),
        reason="Requested fixture effect",
        ownership=(requirement,) if owned else (),
    )
    assert boundary.state.communication.all_messages() == messages_before


@pytest.mark.anyio
async def test_full_access_does_not_grant_plugin_shell_or_network_off(
    tmp_path: Path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    _set_execution(
        boundary,
        sandbox=SandboxMode.FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
        network=False,
    )
    owner = boundary.state.record.context_id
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
        object=NetworkEndpointPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            host="example.test",
            port=443,
        ),
        level=PermissionLevel.READ,
    )
    messages_before = boundary.state.communication.all_messages()
    for requirement in (plugin, external, network):
        with pytest.raises(PermissionDeniedError) as refused:
            await boundary.executor(
                "fixture.effect",
                {},
                operation_id=OperationId(f"refused-{id(requirement)}"),
            ).require_permissions((requirement,), reason="Requested fixture effect")
        assert refused.value.requirements == (requirement,)
    file_requirement = PermissionRequirement(
        object=_target("file", boundary, _OUTSIDE_SANDBOX_FILE),
        level=PermissionLevel.READ_WRITE,
    )
    await boundary.executor(
        "fixture.effect", {}, operation_id=OperationId("file-allowed")
    ).require_permissions((file_requirement,), reason="Requested fixture effect")
    explanations = [
        item
        for item in boundary.state.communication.all_messages()
        if item not in messages_before
    ]
    assert len(explanations) == 3
    assert all(not item.content.request.waits_for_decision for item in explanations)
    assert tuple(
        item.content.request.permissions[0].requirements[0] for item in explanations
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
