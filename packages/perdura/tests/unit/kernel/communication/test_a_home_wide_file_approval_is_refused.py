"""The canonical approval writer accepts a home path. Protection stays a leaving."""

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.native_active_run import admit_active_run
from helpers.native_external_runs import native_external_runs
from helpers.native_permission_approval import resolve_native_approval
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, EscalationKind
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.interaction_protocol import ApprovalDecision
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID


async def _lineage_nodes(opened, leaf):
    nodes = [leaf]
    while nodes[0].parent_context_id is not None:
        parent = await view_context(opened.contexts, nodes[0].parent_context_id)
        nodes.insert(0, parent.record)
    return tuple(nodes)


@pytest.mark.parametrize("selection", ("home", "ancestor", "documents"))
async def test_the_canonical_writer_preserves_the_host_home_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str
):
    home = tmp_path / "decoy-home"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    marker = home / "private.txt"
    marker.write_bytes(b"not-read-or-changed")
    monkeypatch.setenv("HOME", str(home))
    selected = {"home": home, "ancestor": tmp_path, "documents": documents}[selection]
    resources = HostFilesystemResources(None, instance_id=LOCAL_INSTANCE_ID)
    target = resources.prepare_host_target(
        str(selected), FilesystemObjectExtent.DIRECTORY
    )
    try:
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                **target.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            ),
            level=PermissionLevel.READ,
        )
        async with native_external_runs(tmp_path / "instance") as opened:
            context_id, _, claim = await admit_active_run(opened)
            before = await view_context(opened.contexts, context_id)
            kwargs = dict(
                permissions=(
                    PermissionRequest(
                        requirements=(requirement,),
                        reason="Read the selected directory",
                    ),
                ),
                decision=ApprovalDecision.ALWAYS,
                request_key="home-boundary",
            )
            approved, _ = await resolve_native_approval(
                opened, context_id, claim, **kwargs
            )
            assert (
                approved.record.declarations.permissions
                == before.record.declarations.permissions
            )
            assert approved.record.revision == before.record.revision
            protected = PermissionRequirement(
                object=FilesystemPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=requirement.object.namespace,
                    owner_context_id=None,
                    path=str(home / ".ssh" / "id_rsa"),
                    extent=FilesystemObjectExtent.EXACT,
                ),
                level=PermissionLevel.READ,
            )
            nodes = await _lineage_nodes(opened, approved.record)
            asked = resolve_context_permissions(
                ContextLineage(nodes=nodes),
                (requirement, protected),
                goal_epoch=approved.record.permission_goal_epoch,
                home=home,
            )
            assert asked.allowed == (requirement,)
            assert asked.missing == (protected,)
            assert asked.asks[0].kind is EscalationKind.READ_PROTECTED
            refused = resolve_context_permissions(
                ContextLineage(nodes=nodes, approval=ApprovalPolicy.NEVER),
                (requirement, protected),
                goal_epoch=approved.record.permission_goal_epoch,
                home=home,
            )
            assert refused.allowed == (requirement,)
            assert refused.denied == (protected,)
            assert refused.asks == ()
            assert marker.read_bytes() == b"not-read-or-changed"
    finally:
        target.close()
        resources.close()
