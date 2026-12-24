"""Resource sharing is granted by its source, independently of Context ancestry."""

import pytest
from perdura.abi.context_resources import (
    ContextGrantExtent,
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.resource_access import context_resource_access
from perdura.primitive.identities import ContextId, ExportId


@pytest.mark.parametrize("extent", tuple(ContextGrantExtent))
def test_context_control_grants_have_explicit_node_or_subtree_extent(
    extent: ContextGrantExtent,
) -> None:
    caller = ContextId("caller")
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
        declarations=ContextDeclarations(
            resource_grants=(
                ContextResourceGrant(
                    resource=SharedContextResource.CONTEXT,
                    audience=ResourceAudience.CONTEXT,
                    grantee_context_id=caller,
                    export_id=None,
                    access=FileAccess.READ_ONLY,
                    extent=extent,
                ),
            )
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
    )
    assert (
        context_resource_access(
            ContextLineage(nodes=(root,)), caller, SharedContextResource.CONTEXT
        )
        is FileAccess.READ_ONLY
    )
    access = context_resource_access(
        ContextLineage(nodes=(root, child)), caller, SharedContextResource.CONTEXT
    )
    assert access is (
        FileAccess.READ_ONLY if extent is ContextGrantExtent.SUBTREE else None
    )
    assert context_resource_access(child, caller, SharedContextResource.MEMORY) is None
    assert (
        context_resource_access(
            ContextLineage(nodes=(root, child)),
            ContextId("unrelated"),
            SharedContextResource.CONTEXT,
        )
        is None
    )
    revoked = root.model_copy(update={"declarations": ContextDeclarations()})
    assert (
        context_resource_access(
            ContextLineage(nodes=(revoked, child)),
            caller,
            SharedContextResource.CONTEXT,
        )
        is None
    )


def test_context_grants_do_not_infer_containment_authority_or_expand_resource_grants() -> (
    None
):
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
    )
    assert (
        context_resource_access(
            ContextLineage(nodes=(root, child)),
            root.context_id,
            SharedContextResource.CONTEXT,
        )
        is None
    )
    assert (
        context_resource_access(
            ContextLineage(nodes=(root, child)),
            child.context_id,
            SharedContextResource.CONTEXT,
        )
        is FileAccess.READ_WRITE
    )
    with pytest.raises(ValueError):
        ContextResourceGrant(
            resource=SharedContextResource.MEMORY,
            audience=ResourceAudience.ALL_CONTEXTS,
            grantee_context_id=None,
            export_id=None,
            access=FileAccess.READ_ONLY,
            extent=ContextGrantExtent.SUBTREE,
        )


def test_memory_sharing_is_explicit_and_revocable_without_changing_ancestry():
    source = ContextRecord(
        context_id=ContextId("personal"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Personal",
        instructions="",
    )
    child = ContextId("child")
    assert context_resource_access(source, child, SharedContextResource.MEMORY) is None
    grant = ContextResourceGrant(
        resource=SharedContextResource.MEMORY,
        audience=ResourceAudience.CONTEXT,
        grantee_context_id=child,
        export_id=None,
        access=FileAccess.READ_ONLY,
    )
    shared = source.model_copy(
        update={"declarations": ContextDeclarations(resource_grants=(grant,))}
    )
    assert (
        context_resource_access(shared, child, SharedContextResource.MEMORY)
        is FileAccess.READ_ONLY
    )
    assert (
        context_resource_access(
            shared, ContextId("sibling"), SharedContextResource.MEMORY
        )
        is None
    )
    assert context_resource_access(source, child, SharedContextResource.MEMORY) is None


def test_export_grants_name_one_immutable_resource():
    grant = ContextResourceGrant(
        resource=SharedContextResource.EXPORT,
        audience=ResourceAudience.ALL_CONTEXTS,
        grantee_context_id=None,
        export_id=ExportId("report"),
        access=FileAccess.READ_ONLY,
    )
    source = ContextRecord(
        context_id=ContextId("research"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Research",
        instructions="",
        declarations=ContextDeclarations(resource_grants=(grant,)),
    )
    assert (
        context_resource_access(
            source,
            ContextId("reader"),
            SharedContextResource.EXPORT,
            export_id=ExportId("report"),
        )
        is FileAccess.READ_ONLY
    )
    assert (
        context_resource_access(
            source,
            ContextId("reader"),
            SharedContextResource.EXPORT,
            export_id=ExportId("private"),
        )
        is None
    )
    with pytest.raises(ValueError, match="read-only"):
        ContextResourceGrant.model_validate(
            {**grant.model_dump(), "access": FileAccess.READ_WRITE}
        )
    with pytest.raises(ValueError, match="exact Context"):
        ContextResourceGrant.model_validate(
            {**grant.model_dump(), "audience": ResourceAudience.CONTEXT}
        )
