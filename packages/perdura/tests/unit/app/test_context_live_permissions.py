"""Current object rules revoke held effects without replacing their source."""

from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.plugin_acquisition_context import context
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    ApprovalPolicy,
    EscalationKind,
    RequestFlags,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.legacy.runs import run_by_id
from perdura.primitive.identities import ContextId, OperationId

_OWNER = ContextId("child")
_PARENT = ContextId("parent")
_DESTINATION = NetworkDestinationRequirement(host="api.example.test", port=443)


@dataclass
class CurrentLineage:
    current: ContextLineage

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == self.current.nodes[-1].context_id
        return self.current


def _rule(owner, requirement, *, level=None):
    return ObjectPermissionRule(
        id=f"{owner}:{requirement.object.model_dump_json()}",
        object=requirement.object,
        level=requirement.level if level is None else level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=owner,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _lineage(parent_rules=(), child_rules=()):
    parent = ContextRecord(
        context_id=_PARENT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=parent_rules)
        ),
    )
    child = ContextRecord(
        context_id=_OWNER,
        parent_context_id=_PARENT,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=child_rules)
        ),
    )
    return ContextLineage(nodes=(parent, child))


async def test_current_parent_none_does_not_bound_a_sandbox_file_network_or_context(
    tmp_path: Path,
):
    path = tmp_path / "notes.md"
    path.write_bytes(b"held-notes")
    resources = HostFilesystemResources(None, instance_id=LOCAL_INSTANCE_ID)
    target = resources.prepare_host_target(str(path), FilesystemObjectExtent.EXACT)
    try:
        requirements = (
            PermissionRequirement(
                object=FilesystemPermissionObject(**target.identity.model_dump()),
                level=PermissionLevel.READ,
            ),
            network_endpoint_requirement(
                _DESTINATION,
                instance_id=LOCAL_INSTANCE_ID,
                namespace=NetworkNamespace.TASK,
                level=PermissionLevel.READ,
            ),
            PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID, context_id=_PARENT
                ),
                level=PermissionLevel.READ,
            ),
        )
        child_rules = tuple(_rule(_OWNER, requirement) for requirement in requirements)
        source = CurrentLineage(_lineage(child_rules=child_rules))
        resolver = ContextLivePermissions(_OWNER, source)
        assert (await resolver.resolve(requirements)).allowed == requirements
        source.current = _lineage(
            parent_rules=tuple(
                _rule(_PARENT, requirement, level=PermissionLevel.NONE)
                for requirement in requirements
            ),
            child_rules=child_rules,
        )
        still = await resolver.resolve(requirements)
        assert still.allowed == requirements
        assert still.denied == still.missing == still.origins == ()
        source.current = _lineage()
        assert (await resolver.resolve(requirements)).allowed == requirements
        source.current = _lineage().model_copy(update={"network": False})
        offline = await resolver.resolve(
            requirements, flags=RequestFlags(approval=ApprovalPolicy.NEVER)
        )
        assert offline.allowed == (requirements[0], requirements[2])
        assert offline.denied == (requirements[1],)
        assert offline.asks == ()
        assert path.read_bytes() == b"held-notes"
    finally:
        target.close()
        resources.close()


async def test_live_file_directory_read_does_not_authorize_an_outside_write(
    tmp_path: Path,
):
    path = tmp_path / "notes.md"
    path.write_bytes(b"unchanged")
    resources = HostFilesystemResources(None, instance_id=LOCAL_INSTANCE_ID)
    directory = resources.prepare_host_target(
        str(tmp_path), FilesystemObjectExtent.DIRECTORY
    )
    target = resources.prepare_host_target(str(path), FilesystemObjectExtent.EXACT)
    try:
        read = PermissionRequirement(
            object=FilesystemPermissionObject(**target.identity.model_dump()),
            level=PermissionLevel.READ,
        )
        directory_read = PermissionRequirement(
            object=FilesystemPermissionObject(
                **directory.identity.model_dump(),
                extent=FilesystemObjectExtent.DIRECTORY,
            ),
            level=PermissionLevel.READ,
        )
        outside = PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=target.identity.namespace,
                owner_context_id=None,
                path="/srv/perdura-outside/notes.txt",
                extent=FilesystemObjectExtent.EXACT,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        source = CurrentLineage(
            _lineage(parent_rules=(_rule(_PARENT, directory_read),))
        )
        resolver = ContextLivePermissions(_OWNER, source)
        assert (await resolver.resolve((read,))).allowed == (read,)
        asked = await resolver.resolve((outside,))
        assert asked.missing == (outside,)
        assert asked.asks[0].kind is EscalationKind.WRITE_OUTSIDE
        source.current = _lineage(
            parent_rules=(_rule(_PARENT, directory_read),),
            child_rules=(_rule(_OWNER, read, level=PermissionLevel.NONE),),
        )
        assert (await resolver.resolve((read,))).allowed == (read,)
        workspace = Path("/Users/someone/work")
        inside = PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=target.identity.namespace,
                owner_context_id=None,
                path=str(workspace / "notes.md"),
                extent=FilesystemObjectExtent.EXACT,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        assert (
            await resolver.resolve((inside,), workspace_root=workspace)
        ).allowed == (inside,)
        refused_inside = await resolver.resolve(
            (inside,),
            workspace_root=workspace,
            flags=RequestFlags(
                sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER
            ),
        )
        assert refused_inside.denied == (inside,)
        assert refused_inside.asks == ()
        assert path.read_bytes() == b"unchanged"
    finally:
        target.close()
        directory.close()
        resources.close()


async def test_removing_a_file_rule_keeps_a_sandbox_read_and_a_protected_read_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    external = tmp_path / "selected.txt"
    external.write_bytes(b"selected")
    secret = home / ".ssh" / "id_rsa"
    secret.parent.mkdir()
    secret.write_bytes(b"secret")
    async with context(tmp_path / "workspace") as (ctx, source):
        target = await ctx.prepare_file_service_target(
            str(external), required_access=FileAccess.READ_ONLY
        )
        owned_path = ctx.workdir / "owned.txt"
        owned_path.write_bytes(b"owned-workspace")
        owned = await ctx.prepare_file_service_target(
            str(owned_path),
            required_access=FileAccess.READ_ONLY,
        )
        protected = await ctx.prepare_file_service_target(
            str(secret), required_access=FileAccess.READ_ONLY
        )
        try:
            admission = await ctx.admit_filesystem(
                target, required_access=FileAccess.READ_ONLY
            )
            source.grant(admission.requirement)
            async with ctx.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                assert target.read_bytes(route, limit=32) == b"selected"
            source.record = source.record.model_copy(
                update={
                    "declarations": source.record.declarations.model_copy(
                        update={"permissions": PermissionConfiguration()}
                    )
                }
            )
            async with ctx.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                assert target.read_bytes(route, limit=32) == b"selected"
            source.refuse(target.identity)
            async with ctx.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                assert target.read_bytes(route, limit=32) == b"selected"
            with pytest.raises(PermissionError) as refused:
                async with ctx.admit_filesystem_route(
                    protected, required_access=FileAccess.READ_ONLY
                ) as route:
                    pass
            assert not isinstance(refused.value, PermissionDeniedError)
            async with ctx.admit_filesystem_route(
                owned, required_access=FileAccess.READ_ONLY
            ) as route:
                assert owned.read_bytes(route, limit=64) == b"owned-workspace"
        finally:
            owned.close()
            target.close()
            protected.close()


def _network_never(boundary: NativeRunOperationBoundary) -> None:
    run = run_by_id(boundary.state, boundary.template.run_id)
    settings = run.configuration.settings.model_copy(
        update={"network": False, "approval": ApprovalPolicy.NEVER}
    )
    configuration = run.configuration.model_copy(update={"settings": settings})
    boundary.state = boundary.state.with_execution(
        run.model_copy(update={"configuration": configuration})
    )


async def test_network_follows_the_switch_and_a_stored_none_does_not(tmp_path: Path):
    boundary = NativeRunOperationBoundary(tmp_path)
    requirement = network_endpoint_requirement(
        _DESTINATION,
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ,
    )
    state = boundary.state
    grant = _rule(state.record.context_id, requirement)
    none = _rule(
        state.record.context_id, requirement, level=PermissionLevel.NONE
    ).model_copy(update={"id": "current-none"})

    def install(rules):
        current = boundary.state
        boundary.state = current.model_copy(
            update={
                "record": current.record.model_copy(
                    update={
                        "declarations": current.record.declarations.model_copy(
                            update={"permissions": PermissionConfiguration(rules=rules)}
                        )
                    }
                )
            }
        )

    install((grant, none))
    authority = TaskEgressAuthority(
        admission=boundary.executor(
            "network.transport", {}, operation_id=OperationId("network-revocation")
        ),
    )
    before = boundary.state.communication.all_messages()
    assert await authority.authorize(_DESTINATION, level=PermissionLevel.READ) is None
    assert boundary.state.communication.all_messages() == before
    _network_never(boundary)
    with pytest.raises(NetworkEgressDenied) as refused:
        await authority.authorize(_DESTINATION, level=PermissionLevel.READ)
    assert refused.value.refusal is not None
    assert isinstance(refused.value.refusal.to_exception(), PermissionDeniedError)
    [explanation] = [
        item
        for item in boundary.state.communication.all_messages()
        if item not in before
    ]
    assert not explanation.content.request.waits_for_decision
    assert (
        explanation.content.request.permissions[0].requirements
        == refused.value.refusal.requirements
    )
