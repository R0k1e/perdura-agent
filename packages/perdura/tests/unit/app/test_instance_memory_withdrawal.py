"""Memory tools address Context-owned stores through the current tool surface."""

from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.scope_write import ScopeJudgement
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.llm_wiki.memory_driver import MemoryDriver


def _snapshot():
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry.build_tool_docs_snapshot()


def test_memory_tool_signatures_select_their_stores() -> None:
    snapshot = _snapshot()
    signatures = {
        spec.name: spec.signature
        for spec in snapshot.tool_specs
        if spec.module == "wiki" and spec.name in {"read", "search", "write"}
    }

    assert set(signatures) == {"read", "search", "write"}
    assert "context:" not in signatures["write"]
    assert (
        "scope: Literal['workspace', 'personal'] = 'workspace'" in signatures["write"]
    )
    assert "context: AgentHandle | None = None" in signatures["read"]
    assert "context: AgentHandle | None = None" in signatures["search"]


def test_memory_kernel_operations_judge_the_named_context_as_a_place() -> None:
    registrations = MemoryDriver().ops()

    assert {registration.name for registration in registrations} == {
        "memory.write_entry",
        "memory.read_entry",
        "memory.search_entries",
    }
    for registration in registrations:
        assert registration.scope_argument is not None
        assert registration.scope_argument.judged is ScopeJudgement.PLACE
        assert registration.scope_argument.argument == "context_id"
