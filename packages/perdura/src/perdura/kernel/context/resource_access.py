"""Source-owned resource authorization; references and ancestry grant no access."""

from collections.abc import Iterable

from perdura.abi.context_resources import (
    ContextGrantExtent,
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, ExportId


def parent_context_control_grant(parent_id: ContextId) -> ContextResourceGrant:
    return ContextResourceGrant(
        resource=SharedContextResource.CONTEXT,
        audience=ResourceAudience.CONTEXT,
        grantee_context_id=parent_id,
        export_id=None,
        access=FileAccess.READ_WRITE,
        extent=ContextGrantExtent.NODE,
    )


def context_resource_access(
    source: ContextRecord | ContextLineage,
    grantee: ContextId,
    resource: SharedContextResource,
    *,
    export_id: ExportId | None = None,
) -> FileAccess | None:
    if (resource is SharedContextResource.EXPORT) != (export_id is not None):
        raise ValueError("Resource authorization requires the exact export identity")
    if isinstance(source, ContextLineage):
        if resource is not SharedContextResource.CONTEXT:
            raise ValueError(
                "Private resource authorization reads only its source node"
            )
        records = source.nodes
        owner = records[-1]
    else:
        if resource is SharedContextResource.CONTEXT:
            raise ValueError(
                "Context control authorization requires its actual lineage"
            )
        owner = source
        records = (source,)
    if owner.context_id == grantee:
        return (
            FileAccess.READ_ONLY
            if resource is SharedContextResource.EXPORT
            else FileAccess.READ_WRITE
        )
    return granted_access(
        (
            grant
            for record in records
            for grant in record.declarations.resource_grants
            if record.context_id == owner.context_id
            or grant.extent is ContextGrantExtent.SUBTREE
        ),
        grantee,
        resource,
        export_id=export_id,
    )


def granted_access(
    grants: Iterable[ContextResourceGrant],
    grantee: ContextId,
    resource: SharedContextResource,
    *,
    export_id: ExportId | None = None,
) -> FileAccess | None:
    """What these grants of one source give another Context."""

    matched = tuple(
        grant.access
        for grant in grants
        if grant.resource is resource
        and grant.export_id == export_id
        and (
            grant.audience is ResourceAudience.ALL_CONTEXTS
            or grant.grantee_context_id == grantee
        )
    )
    if FileAccess.READ_WRITE in matched:
        return FileAccess.READ_WRITE
    return FileAccess.READ_ONLY if matched else None
