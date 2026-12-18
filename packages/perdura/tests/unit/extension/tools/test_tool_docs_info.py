"""Behavior tests for progressive info documentation."""

from __future__ import annotations

import json
import pickle
from functools import cache
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.builtin_plugins import builtin_plugin_module, register_standard_plugins
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.tool.catalog import module_info_catalog, project_callable_capabilities
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.shape_documentation import (
    signature_with_inline_shapes,
)
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.namespace_value_graph import (
    ValueGraphEncoding,
    complete_value_graph,
    encode_names,
)
from perdura.plugins.builtin.primitives.primitives import InfoTool
from perdura.plugins.tool.docs import UNDOCUMENTED_INFO_KIND, InfoDoc
from perdura.plugins.tool.docs import render_info as _render_info


@cache
def _tool_docs_snapshot() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry.build_tool_docs_snapshot()


def render_info(target: object | str | None = None) -> InfoDoc:
    return _render_info(target, tool_docs_snapshot=_tool_docs_snapshot())


def _snapshot_without(module: str) -> ToolDocsSnapshot:
    """Withdraw a module's Tools and Handle types from the effective snapshot."""

    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    snapshot = registry.build_tool_docs_snapshot(
        tool_specs=tuple(
            spec for spec in registry.visible_tool_specs() if spec.module != module
        )
    )
    return snapshot.model_copy(
        update={
            "handle_specs": tuple(
                spec
                for spec in snapshot.handle_specs
                if spec.visible_prefix != module
                and not spec.visible_prefix.startswith(f"{module}.")
            )
        }
    )


def _capability_modules(snapshot: ToolDocsSnapshot) -> set[str]:
    """Every module the [Capabilities] projection names."""

    return {
        capability.name
        for capability in project_callable_capabilities(snapshot)
        if capability.kind == "module"
    }


def _index_modules(snapshot: ToolDocsSnapshot) -> set[str]:
    """Every module the man() index lists: a name whose own page is a module."""

    index = _render_info(None, tool_docs_snapshot=snapshot)
    return set(index.related)


@pytest.mark.parametrize("withdrawn", ("shell", "workspace.plugins.dev"))
def test_the_manual_shows_the_modules_the_catalog_names(withdrawn: str) -> None:
    """MAN-THE-MANUAL-FOLLOWS-THE-CATALOG: a module the Task holds no Tool of is
    in neither surface, by name or under its parent."""

    whole = _tool_docs_snapshot()
    without = _snapshot_without(withdrawn)
    parent = withdrawn.rpartition(".")[0]

    assert _index_modules(whole) == _capability_modules(whole)
    assert _index_modules(without) == _capability_modules(whole) - {withdrawn}
    assert _render_info(withdrawn, tool_docs_snapshot=whole).kind == "module"
    assert (
        _render_info(withdrawn, tool_docs_snapshot=without).kind
        == UNDOCUMENTED_INFO_KIND
    )
    if parent:
        related = set(_render_info(parent, tool_docs_snapshot=whole).related) - set(
            _render_info(parent, tool_docs_snapshot=without).related
        )
        assert related == {withdrawn}


@pytest.mark.anyio
async def test_private_package_man_values_restore_in_a_fresh_process(
    tmp_path: Path,
) -> None:
    renderer = builtin_plugin_module("primitives", "perdura.plugins.tool.docs")
    doc = renderer.render_info("browser", tool_docs_snapshot=_tool_docs_snapshot())
    namespace = object()
    items: dict[str, object] = {"docs": doc}
    dumped = complete_value_graph(
        items,
        encode_names(
            items,
            current_namespace=namespace,
            object_limit_bytes=None,
            record_sharing=True,
        ),
        ValueGraphEncoding(current_namespace=namespace, nested_handle_paths={}),
    )
    assert not dumped.omitted
    payload = tmp_path / "documentation-value-graph.pickle"
    payload.write_bytes(
        pickle.dumps(
            (dumped.skeleton, [bytes(buffer.view) for buffer in dumped.buffers])
        )
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        restored = await anyio.run_process(
            [
                "uv",
                "run",
                "--no-sync",
                "python",
                "-c",
                """import json
import pickle
import sys
from pathlib import Path
from perdura.abi.tool.info_doc import InfoDoc
from perdura.kernel.execution.namespace_value_graph import load_value_graph

skeleton, buffers = pickle.loads(Path(sys.argv[1]).read_bytes())
items = load_value_graph(
    skeleton, buffers=buffers,
    current_namespace=object(), restored_handles={},
).items
doc = items['docs']
assert isinstance(doc, InfoDoc)
assert doc.tools and doc.handles
print(json.dumps({
    'value': doc.model_dump(mode='json'),
    'text': str(doc), 'lines': doc.splitlines(),
    'contains': doc.target in doc, 'count': doc.count(doc.target),
}))
""",
                str(payload),
            ],
            env=subprocess_environment(),
        )
    assert json.loads(restored.stdout) == {
        "value": doc.model_dump(mode="json"),
        "text": str(doc),
        "lines": doc.splitlines(),
        "contains": doc.target in doc,
        "count": doc.count(doc.target),
    }


class TestToolDocProvider:
    def test_info_named_module_returns_string(self):
        doc = render_info("browser")

        assert isinstance(doc, InfoDoc)
        assert doc.kind == "module"
        assert doc.tools
        assert doc.handles

    def test_one_info_browser_covers_tools_and_reachable_handle_methods(self):
        snapshot = _tool_docs_snapshot()
        doc = render_info("browser")
        catalog_tools, catalog_handles = module_info_catalog(snapshot, "browser")

        assert {member.name for member in doc.tools} == {
            member.name for member in catalog_tools
        }
        handle_names = {handle.name for handle in doc.handles}
        assert handle_names == {handle.name for handle in catalog_handles}
        assert "PageHandle" in handle_names
        assert "LocatorHandle" in handle_names
        method_names = {
            method.name for handle in doc.handles for method in handle.methods
        }
        assert "screenshot" in method_names
        assert "get_by_role" in method_names

    def test_one_info_shell_and_web_cover_reachable_handle_methods(self):
        for module_name in ("shell", "web"):
            doc = render_info(module_name)
            assert isinstance(doc, InfoDoc)
            assert doc.tools
            assert doc.handles
            method_names = {
                f"{handle.name}.{method.name}"
                for handle in doc.handles
                for method in handle.methods
            }
            if module_name == "shell":
                assert "ShellSessionHandle.spawn" in method_names
            else:
                assert any(name.endswith(".cancel") for name in method_names)

    def test_email_tools_are_registered_only_under_im_email(self):
        modules = {spec.module for spec in _tool_docs_snapshot().tool_specs}

        assert "comms.email" in modules
        assert "comms.email.setup" in modules

    def test_info_workspace_parent_module_navigates_to_its_children(self):
        doc = render_info("workspace")
        assert doc.kind == "module"
        assert {"workspace.plugins", "workspace.settings"} <= set(doc.related)

    def test_the_runtime_namespace_is_gone(self):
        assert {
            render_info(target).kind for target in ("runtime", "runtime.package")
        } == {UNDOCUMENTED_INFO_KIND}

    def test_me_packages_is_documented_as_its_handle_type(self):
        doc = render_info("PackagesHandle")
        assert doc.kind == "handle"
        assert {method.name for handle in doc.handles for method in handle.methods} >= {
            "install",
            "list",
            "remove",
        }
        install = render_info("PackagesHandle.install")
        assert install.kind == "handle_method"
        assert install.text.startswith("async def install(")

    @pytest.mark.parametrize("target", ("packages", "me.packages"))
    def test_receiver_only_module_is_a_navigable_manual(self, target: str) -> None:
        snapshot = _tool_docs_snapshot()
        receiver_only = ToolDocsSnapshot(
            handle_specs=tuple(
                spec
                for spec in snapshot.handle_specs
                if spec.handle_type == "PackagesHandle"
            )
        )
        doc = _render_info(target, tool_docs_snapshot=receiver_only)
        assert doc.kind == "module"
        assert doc.target == "packages"
        assert {handle.name for handle in doc.handles} >= {"PackagesHandle"}
        method = _render_info(
            "PackagesHandle.install", tool_docs_snapshot=receiver_only
        )
        assert method.kind == "handle_method"

    def test_info_events_module_exposes_registered_contracts(self):
        snapshot = _tool_docs_snapshot()
        doc = render_info("events")
        declared = {
            spec.name: signature_with_inline_shapes(spec.signature, snapshot.shape_docs)
            for spec in snapshot.tool_specs
            if spec.module == "events"
        }
        assert {tool.name: tool.signature for tool in doc.tools} == declared
        assert {"events.action", "events.source", "events.webhook"} <= set(doc.related)

    def test_info_events_action_module_exposes_builder_surface(self):
        snapshot = _tool_docs_snapshot()
        doc = render_info("events.action")
        declared = {
            spec.name: signature_with_inline_shapes(spec.signature, snapshot.shape_docs)
            for spec in snapshot.tool_specs
            if spec.module == "events.action"
        }
        assert {tool.name: tool.signature for tool in doc.tools} == declared

    def test_info_im_module_exposes_namespace_connect_methods(self):
        doc = render_info("comms")

        assert {"comms.email", "comms.feishu", "comms.telegram", "comms.weixin"} <= set(
            doc.related
        )
        assert "IMConfiguredProfileHandle" in {handle.name for handle in doc.handles}

    def test_info_im_provider_returns_setup_contract(self):
        doc = render_info("comms.telegram")

        assert doc.kind == "module"
        assert "comms.telegram.setup" in doc.related

    def test_info_im_provider_setup_module_renders_its_registered_signatures(self):
        # A session is stopped through the Handle that owns it, so the module
        # registers exactly these two callables.
        assert sorted(
            spec.qualified_name.split(".")[-1]
            for spec in _tool_docs_snapshot().tool_specs
            if spec.qualified_name.startswith("comms.telegram.setup.")
        ) == ["begin", "refresh"]

    def test_info_mcp_module_exposes_named_shapes(self):
        doc = render_info("mcp")

        assert doc.handles
        assert any(handle.name == "MCPCallHandle" for handle in doc.handles)

    def test_info_shell_module_exposes_named_shapes(self):
        doc = render_info("shell")

        assert doc.handles
        assert any(handle.name == "ShellSessionHandle" for handle in doc.handles)
        assert any(
            method.name == "spawn"
            for handle in doc.handles
            for method in handle.methods
        )

    def test_info_context_secret_store_returns_an_opaque_reference(self):
        snapshot = _tool_docs_snapshot()
        store = next(
            spec
            for spec in snapshot.tool_specs
            if spec.qualified_name == "workspace.secrets.store"
        )
        assert store.signature.endswith("-> OpaqueSecretRef")
        assert render_info("workspace.secrets.store").kind == "tool"

    def test_info_context_documents_registered_signatures_and_native_handles(self):
        snapshot = _tool_docs_snapshot()
        doc = render_info("agents")
        declared = {
            spec.name: signature_with_inline_shapes(spec.signature, snapshot.shape_docs)
            for spec in snapshot.tool_specs
            if spec.module == "agents"
        }
        assert {tool.name: tool.signature for tool in doc.tools} == declared
        assert {"AgentHandle"} <= {handle.name for handle in doc.handles}

    def test_info_of_a_stubbed_module_is_stable_across_repeated_calls(self):
        """CAT-001/CAT-002: a name-only module resolves via man(module) before first
        use, and the Mailbox retains that observation like any other content
        until a window jump evicts it -- which only holds if a second call in
        the same window would return the identical content a retained first
        call already carries. render_info/render_module_catalog take no
        state and no clock, so this is exactly that: byte-identical output
        for the same snapshot, whether asked once or twice."""
        first = render_info("browser")
        second = render_info("browser")

        assert first == second
        assert first is not None and first != ""

    def test_the_moved_modules_are_documented_under_workspace(self):
        """MODULE-001: each moved module answers man() with its own tools."""
        documented = {
            module: {tool.name for tool in render_info(module).tools}
            for module in ("workspace.plugins", "workspace.plugins.dev")
        }

        assert documented == {
            "workspace.plugins": {
                "list",
                "search",
                "install",
                "install_remote",
                "enable",
                "configure",
                "disable",
            },
            "workspace.plugins.dev": {"new", "pack", "checkout"},
        }

    def test_the_former_module_names_document_nothing(self):
        """MODULE-002: the names the tools moved from are not documentation targets."""
        former_targets = ("plugin", "plugin.list", "runtime.install")

        assert {render_info(target).kind for target in former_targets} == {
            UNDOCUMENTED_INFO_KIND
        }

    def test_info_email_module_summary_exposes_reply_signature(self):
        doc = render_info("comms.email")

        assert any(handle.name == "EmailMessageHandle" for handle in doc.handles)


def _info_tool(namespace_ref: object | None = None) -> InfoTool:
    """An ``InfoTool`` reading the live documentation snapshot.

    The snapshot is the real one: whether a name is documented is the question
    ``InfoTool`` asks first, so a stand-in snapshot would decide the branch
    under test.
    """

    tool = InfoTool()
    tool.setup(
        MagicMock(
            tool_docs_snapshot=_tool_docs_snapshot(),
            namespace_ref=namespace_ref,
        )
    )
    return tool


class TestInfoTool:
    @pytest.mark.asyncio
    async def test_info_tool_returns_index_with_no_target(self):
        result = await _info_tool()()

        assert isinstance(result, InfoDoc)
        assert result.kind == "index"

    @pytest.mark.asyncio
    async def test_info_tool_returns_the_page_and_shows_it_as_output(self, capsys):
        result = await _info_tool()("browser")

        assert isinstance(result, InfoDoc)
        assert capsys.readouterr().out == f"{result}\n"

    @pytest.mark.asyncio
    async def test_info_tool_returns_task_concept_for_named_target(self):
        result = await _info_tool()("task")

        assert isinstance(result, InfoDoc)

    @pytest.mark.asyncio
    async def test_info_tool_resolves_public_runtime_name_from_namespace(self):
        namespace_ref = MagicMock()
        namespace_ref.resolve_public_name.return_value = ChannelHandle(
            channel_id="channel:task-ui:task-1",
            owner_context_id="context-1",
        )

        result = await _info_tool(namespace_ref)("dashboard")
        assert result == render_info(namespace_ref.resolve_public_name.return_value)

    @pytest.mark.asyncio
    async def test_a_documented_module_name_wins_over_the_bound_object(self):
        """INFO-SHOWN-001: the folded module's page, not the module object.

        Every folded module name is bound in the sandbox as a module proxy, and
        rendering that object gives one line per tool. The documented page is
        what the name answers; the object is still reachable by passing it.
        """

        namespace_ref = MagicMock()
        namespace_ref.resolve_public_name.return_value = ChannelHandle(
            channel_id="channel:task-ui:task-1",
            owner_context_id="context-1",
        )

        result = await _info_tool(namespace_ref)("shell")

        assert result.kind == "module"
        assert {handle.name for handle in result.handles} == {
            "ShellInvocationHandle",
            "ShellSessionHandle",
        }
        assert result == render_info("shell")


class TestADirectCallIsTheStepsOutput:
    """INFO-PAGE-IS-THE-STEPS-OUTPUT: the page is written where print writes."""

    @pytest.mark.asyncio
    async def test_a_direct_call_writes_exactly_what_print_would(self, capsys):
        doc = await _info_tool()("shell")
        written = capsys.readouterr().out

        print(str(doc))
        printed = capsys.readouterr().out

        assert written == printed
        assert isinstance(doc, InfoDoc)
