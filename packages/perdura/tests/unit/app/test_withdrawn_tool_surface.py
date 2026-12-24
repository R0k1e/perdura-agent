"""Object authority and callable catalog availability are separate facts."""

import pytest
from helpers.tool_surfaces import register_tool_classes
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import (
    AVAILABLE,
    PERSONAL_ONLY,
    WORKERS_ONLY,
    AgentRole,
    CallableAvailability,
)
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.specification import (
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.primitive.identities import ContextId, InstanceId

_CALLER = ContextId("catalog-caller")
_INSTANCE = InstanceId("catalog-fixture")


def _registry(availability: CallableAvailability = AVAILABLE) -> PluginRegistry:
    registry = PluginRegistry()
    spec = ToolSpec(
        name="read",
        description="Read one selected Context.",
        tier=ToolTier.NAMED,
        signature="read(context_id)",
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
        availability=availability,
    )
    reader = type("ContextReader", (Tool,), {"contract": spec})
    register_tool_classes(registry, "contexts", tools=(reader,))
    return registry


def _target(name: str) -> ContextPermissionObject:
    return ContextPermissionObject(instance_id=_INSTANCE, context_id=ContextId(name))


def _rule(
    target: ContextPermissionObject, level: PermissionLevel
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=f"private-rule-{target.context_id}",
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CALLER,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _lineage(*rules: ObjectPermissionRule, worker: bool = False) -> ContextLineage:
    parent = ContextId("catalog-parent") if worker else None
    caller = ContextRecord(
        context_id=_CALLER,
        parent_context_id=parent,
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title="Catalog",
        instructions="Read Contexts",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=rules)
        ),
    )
    return ContextLineage(
        nodes=(
            ContextRecord(
                context_id=parent,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Parent",
                instructions="Delegate",
            ),
            caller,
        )
        if parent is not None
        else (caller,)
    )


class _CurrentLineage:
    def __init__(self, lineage: ContextLineage):
        self.current = lineage

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == _CALLER
        return self.current


@pytest.mark.anyio
async def test_one_object_none_does_not_hide_a_tool_that_can_read_another_object():
    blocked, allowed = _target("blocked-context"), _target("allowed-context")
    lineage = _lineage(
        _rule(blocked, PermissionLevel.NONE), _rule(allowed, PermissionLevel.READ)
    )
    registry = _registry()
    snapshot = registry.build_context_tool_docs_snapshot(resolve_context(lineage))
    assert any(
        spec.module == "contexts" and spec.name == "read"
        for spec in snapshot.tool_specs
    )

    live = ContextLivePermissions(_CALLER, _CurrentLineage(lineage))
    blocked_request = PermissionRequirement(object=blocked, level=PermissionLevel.READ)
    allowed_request = PermissionRequirement(object=allowed, level=PermissionLevel.READ)
    denied = await live.resolve((blocked_request,))
    admitted = await live.resolve((allowed_request,))
    assert denied.allowed == (blocked_request,)
    assert denied.denied == denied.missing == ()
    assert admitted.allowed == (allowed_request,)
    assert not admitted.denied and not admitted.missing
    assert "private-rule-blocked-context" not in snapshot.model_dump_json()
    assert "private-rule-allowed-context" not in snapshot.model_dump_json()


@pytest.mark.parametrize(
    "availability,worker,visible",
    [
        (PERSONAL_ONLY, False, True),
        (PERSONAL_ONLY, True, False),
        (WORKERS_ONLY, False, False),
        (WORKERS_ONLY, True, True),
    ],
)
def test_actual_role_availability_still_controls_the_callable(
    availability, worker, visible
):
    snapshot = _registry(availability).build_context_tool_docs_snapshot(
        resolve_context(_lineage(worker=worker))
    )
    assert (
        any(
            spec.module == "contexts" and spec.name == "read"
            for spec in snapshot.tool_specs
        )
        is visible
    )
