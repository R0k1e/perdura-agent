"""Property coverage for the effective ``man()`` catalog."""

from __future__ import annotations

from functools import cache
from unittest.mock import MagicMock

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.tool.catalog import reachable_handle_specs
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.registration import ContractRegistry, validate_handle_attributes
from perdura.abi.tool.specification import (
    HandleAttributeSpec,
    HandleDisclosureTier,
    HandleSpec,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.browser.browser import PageHandle
from perdura.plugins.tool.docs import render_info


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


def test_browser_devices_are_reached_through_noncall_attribute_edges() -> None:
    snapshot = _tool_docs_snapshot()
    specs = {spec.handle_type: spec for spec in snapshot.handle_specs}
    reached = reachable_handle_specs(["BrowserSession"], specs.get)
    devices = {"KeyboardHandle", "MouseHandle", "TouchscreenHandle"}
    assert devices <= {spec.handle_type for spec in reached}
    page = specs["PageHandle"]
    assert {item.name: item.return_handle_type for item in page.attributes} == {
        "keyboard": "KeyboardHandle",
        "mouse": "MouseHandle",
        "touchscreen": "TouchscreenHandle",
    }
    property_names = {attribute.name for attribute in page.attributes}
    assert property_names.isdisjoint({method.name for method in page.methods})
    documented = render_info("PageHandle", tool_docs_snapshot=snapshot)
    assert documented.handles[0].attributes == page.attributes
    assert (
        render_info("PageHandle.keyboard", tool_docs_snapshot=snapshot).kind
        == "handle_attribute"
    )


def _attribute_handle(name: str, target: str, attribute: str = "child") -> HandleSpec:
    return HandleSpec(
        handle_type=name,
        description="Synthetic graph node",
        resource_type="graph",
        visible_prefix="graph",
        identity_fields=(),
        tier=HandleDisclosureTier.CHAIN,
        attributes=(
            HandleAttributeSpec(
                name=attribute, description="Local child", return_handle_type=target
            ),
        ),
    )


def test_attribute_cycles_share_the_method_graph_and_missing_targets_are_refused() -> (
    None
):
    first = _attribute_handle("First", "Second")
    second = _attribute_handle("Second", "First")
    specs = {spec.handle_type: spec for spec in (first, second)}
    assert [
        spec.handle_type
        for spec in reachable_handle_specs(["First", "Second"], specs.get)
    ] == ["First", "Second"]
    registry = ContractRegistry()
    registry.register_handle(first)
    with pytest.raises(ValueError, match="missing handle"):
        registry.validate_references()
    registry.register_handle(second)
    registry.validate_references()


def test_attribute_declarations_reject_collisions_and_effectful_getters() -> None:
    first = _attribute_handle("First", "Second")
    with pytest.raises(ValueError, match="colliding attribute"):
        HandleSpec.model_validate(
            {**first.model_dump(), "attributes": first.attributes * 2}
        )
    with pytest.raises(ValueError, match="colliding attribute"):
        _attribute_handle("First", "Second", attribute="state")
    with pytest.raises(ValueError, match="synchronous property"):
        validate_handle_attributes(
            type("First", (), {"child": lambda self: None}), first
        )

    async def effectful(self):
        return None

    with pytest.raises(ValueError, match="synchronous property"):
        validate_handle_attributes(
            type("First", (), {"child": property(effectful)}), first
        )


def test_withdrawn_attribute_target_cannot_be_read_from_an_imported_page_class() -> (
    None
):
    snapshot = _tool_docs_snapshot()
    selected = snapshot.model_copy(
        update={
            "handle_specs": tuple(
                spec.model_copy(update={"attributes": ()})
                if spec.handle_type == "PageHandle"
                else spec
                for spec in snapshot.handle_specs
            ),
        }
    )
    context = MagicMock()
    context.tool_docs_snapshot = selected
    set_sandbox_ctx(context)
    try:
        page = PageHandle(browser_id="browser", page_id="page")
        with pytest.raises(AttributeError):
            _ = page.keyboard
        context.tool_docs_snapshot = snapshot
        for attribute in PageHandle.contract.attributes:
            device = getattr(page, attribute.name)
            repeated = getattr(page, attribute.name)
            assert type(device).__name__ == attribute.return_handle_type
            assert device.serialize() == repeated.serialize()
            assert device.identity_data() == page.identity_data()
        context.sys_call.assert_not_called()
        context.append_tool_call.assert_not_called()
    finally:
        set_sandbox_ctx(None)
