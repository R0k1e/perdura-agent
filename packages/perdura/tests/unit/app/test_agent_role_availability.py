"""Role availability is shared by the effective catalog and call admission."""

import pytest
from helpers.builtin_plugins import builtin_registry
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.plugins.tool.docs import render_info
from perdura.primitive.identities import ContextId

_LAYERS = (AgentRole.PERSONAL, AgentRole.WORKSPACE, AgentRole.CHILD)


def _configuration(depth: int, *, leaf: AgentRole | None = None):
    """A lineage whose nodes record their layers; ``leaf`` overrides the last."""

    nodes = []
    for index in range(depth):
        layer = _LAYERS[min(index, 2)]
        if index == depth - 1 and leaf is not None:
            layer = leaf
        nodes.append(
            ContextRecord(
                context_id=ContextId(f"agent-{index}"),
                parent_context_id=None if not nodes else nodes[-1].context_id,
                layer=layer,
                instructions="Work",
            )
        )
    return resolve_context(ContextLineage(nodes=tuple(nodes)))


def test_the_catalog_follows_the_recorded_layer_not_the_depth():
    """A Context is offered its recorded layer's calls wherever it sits."""

    registry = builtin_registry()

    def available(depth: int, leaf: AgentRole) -> set[str]:
        snapshot = registry.build_context_tool_docs_snapshot(
            _configuration(depth, leaf=leaf)
        )
        return {spec.qualified_name for spec in snapshot.tool_specs}

    space_writes = {"workspace.settings.configure", "workspace.plugins.install"}
    assert space_writes <= available(3, AgentRole.WORKSPACE)
    assert not space_writes & available(2, AgentRole.CHILD)


_INSTANCE = {
    "instance.secrets.delete",
    "instance.plugins.enable",
    "instance.plugins.disable",
    "instance.plugins.configure",
    "instance.plugins.remove",
    "instance.settings.write",
}


@pytest.mark.parametrize(
    "depth, masked",
    (
        (
            1,
            {
                "agents.create",
                "browser.create",
                "shell.new_session",
                "shell.spawn",
            },
        ),
        (2, {"workspace.open", "workspace.list", *_INSTANCE}),
        (
            3,
            {
                "workspace.open",
                "workspace.list",
                "workspace.settings.configure",
                "workspace.plugins.enable",
                "workspace.plugins.configure",
                "workspace.plugins.disable",
                "workspace.secrets.store",
                "workspace.secrets.delete",
                "mcp.register",
                "workspace.plugins.install",
                "workspace.plugins.install_remote",
                *_INSTANCE,
            },
        ),
    ),
)
def test_the_effective_catalog_omits_unavailable_tools(depth, masked):
    registry = builtin_registry()
    full = {
        spec.qualified_name for spec in registry.build_tool_docs_snapshot().tool_specs
    }
    selected = registry.build_context_tool_docs_snapshot(_configuration(depth))
    available = {spec.qualified_name for spec in selected.tool_specs}
    # Personal subscribes only to the messages it receives; timer, file,
    # webhook and WorkItem sources belong to workspaces.
    events = (
        {name for name in full if name.startswith("events.")}
        - {
            "events.subscribe",
            "events.unsubscribe",
            "events.list_subscriptions",
            "events.source.messages",
        }
        if depth == 1
        else set()
    )
    assert available == full - masked - events
    (handle,) = [
        spec for spec in selected.handle_specs if spec.handle_type == "AgentHandle"
    ]
    methods = {method.name for method in handle.methods}
    writes = {
        "workspace.settings.configure",
        "workspace.plugins.enable",
        "workspace.plugins.configure",
        "workspace.plugins.disable",
        "workspace.secrets.store",
    }
    assert available & writes == (set() if depth == 3 else writes)
    assert {
        "workspace.settings.read",
        "workspace.settings.schema",
        "workspace.secrets.list",
    } <= available
    assert (
        not {
            "settings",
            "settings_schema",
            "configure",
            "enable_plugin",
            "configure_plugin",
            "disable_plugin",
            "secrets",
            "store_secret",
        }
        & methods
    )
    assert {"delegate", "history"} <= methods
    personal_operations = {
        "pause",
        "resume",
        "rename",
        "revise",
        "delete",
    }
    assert methods & personal_operations == (
        personal_operations if depth == 1 else set()
    )
    assert {"send", "delegate", "history", "cancel", "close", "reopen"} <= methods
    assert "submit" not in methods


@pytest.mark.parametrize("depth", (1, 2, 3))
def test_the_info_index_signs_exactly_the_role_available_calls(depth):
    snapshot = builtin_registry().build_context_tool_docs_snapshot(
        _configuration(depth)
    )
    index = render_info(tool_docs_snapshot=snapshot)
    assert {tool.name for tool in index.tools} == {
        spec.qualified_name for spec in snapshot.tool_specs
    }
    indexed = {handle.name: handle for handle in index.handles}
    assert set(indexed) == {handle.handle_type for handle in snapshot.handle_specs}
    for handle in snapshot.handle_specs:
        methods = indexed[handle.handle_type].methods
        assert {method.name for method in methods} == {
            method.name for method in handle.methods
        }
        assert all(method.signature for method in methods)


_PLUGIN_MUTATIONS = (
    "plugin_prepare_install",
    "plugin_install",
    "plugin_prepare_remote_install",
    "plugin_install_remote",
    "workspace.plugins.enable",
    "workspace.plugins.configure",
    "workspace.plugins.disable",
)


@pytest.mark.parametrize("operation", _PLUGIN_MUTATIONS)
def test_only_a_role_that_owns_a_space_is_admitted_to_a_plugin_mutation(operation):
    registry = builtin_registry()
    condition = registry.resolve_syscall_availability(operation)
    caller = ContextId("agent-1")

    assert condition is not None
    assert not condition.allows(AgentRole.CHILD, caller=caller, arguments={})
    assert condition.allows(AgentRole.WORKSPACE, caller=caller, arguments={})
    assert condition.allows(AgentRole.PERSONAL, caller=caller, arguments={})


@pytest.mark.parametrize(
    "operation",
    (
        "plugin_remove",
        "instance.secrets.delete",
        "instance.plugins.enable",
        "instance.plugins.disable",
        "instance.plugins.configure",
        "instance.settings.write",
        "agents.rename",
        "agents.revise",
        "agents.delete",
    ),
)
def test_only_personal_is_admitted_to_an_instance_or_workspace_operation(operation):
    condition = builtin_registry().resolve_syscall_availability(operation)
    caller = ContextId("agent-1")

    assert condition is not None
    assert condition.allows(AgentRole.PERSONAL, caller=caller, arguments={})
    assert not condition.allows(AgentRole.WORKSPACE, caller=caller, arguments={})
    assert not condition.allows(AgentRole.CHILD, caller=caller, arguments={})


@pytest.mark.parametrize("operation", ("plugin_list", "plugin_search", "plugin_pack"))
def test_a_worker_still_reads_the_catalog_and_authors_a_package(operation):
    condition = builtin_registry().resolve_syscall_availability(operation)

    assert condition is not None
    assert condition.allows(AgentRole.CHILD, caller=ContextId("agent-2"), arguments={})
