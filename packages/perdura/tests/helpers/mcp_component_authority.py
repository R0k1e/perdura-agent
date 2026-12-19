"""Canonical authority for direct MCP component tests, not Host admission evidence."""

from types import SimpleNamespace

from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionObject,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId

from helpers.granted_objects import granted


def bind_component_authority(
    context: SimpleNamespace, *, targets: tuple[PermissionObject, ...]
) -> None:
    """Bind only explicitly selected objects through the current sole resolver."""
    owner = ContextId(context.context_id)
    record = ContextRecord(
        context_id=owner,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Exercise the selected MCP component resources",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(
                rules=tuple(
                    ObjectPermissionRule(
                        id=f"component-{index}",
                        object=target,
                        level=PermissionLevel.READ_WRITE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                        owner_context_id=owner,
                        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                    )
                    for index, target in enumerate(targets)
                )
            )
        ),
    )

    class CurrentLineage:
        async def lineage(self, context_id: ContextId) -> ContextLineage:
            assert context_id == owner
            return ContextLineage(nodes=(record,))

    live = ContextLivePermissions(owner, CurrentLineage())

    async def require_permissions(
        requirements, *, ownership=(), refusal_aliases=(), reason=None, disclosure=None
    ):
        decision = await live.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)
        return granted(requirements)

    context.require_permissions = require_permissions
    context.live_permissions = live
