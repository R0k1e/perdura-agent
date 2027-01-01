from __future__ import annotations

from hashlib import sha256
from importlib import import_module
from pathlib import Path

import pytest
from helpers.tool_surfaces import register_tool_classes
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declaration_document import PluginToolSurfaceDocument
from perdura.abi.plugin.hooks import HookPhase, HookResult
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import (
    INSTANCE_CONTRIBUTION_OWNER,
)
from perdura.abi.plugin.provider import ProviderSpec
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolEffect,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.specification import ToolGist, ToolResultEmission, ToolTier
from perdura.abi.tool.visible_handles import ApprovalRequestHandle
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.plugin_host.tool_admission import handle_class_spec
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion


class _PingTool(Tool):
    contract = tool_contract(
        name="ping",
        description="Return one test response.",
        signature="await unit.ping() -> dict[str, object]",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> dict[str, object]:
        return {}


class _SilentTool(Tool):
    contract = tool_contract(
        name="silent",
        description="A terminal op that emits no visible tool_result.",
        signature="await unit.silent() -> None",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.NONE,
        effect=ToolEffect.OBSERVE,
        result_emission=ToolResultEmission.SUPPRESS,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> None:
        return None


def _package_manifest(version: str) -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": PluginName("acme"),
            "version": PluginVersion(version),
            "description": "acme",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )


def _package_registration(version: str) -> PluginPackageRegistration:
    content = version.encode("utf-8")
    return PluginPackageRegistration(
        manifest=_package_manifest(version),
        root=Path(f"/plugins/acme/{version}"),
        content=content,
        content_digest=PluginContentDigest(sha256(content).hexdigest()),
        provided_surfaces=frozenset(),
    )


def test_list_plugin_packages_orders_versions_naturally_not_lexicographically() -> None:
    registry = PluginRegistry()
    # Registered out of natural order and in an order where Python's default
    # string comparison would misplace "0.10.0" before "0.9.0" (lexicographic
    # comparison treats the character "1" as less than "9").
    registry.record_plugin_package(_package_registration("0.10.0"))
    registry.record_plugin_package(_package_registration("0.9.0"))

    versions = tuple(
        str(registration.manifest.version)
        for registration in registry.list_plugin_packages()
    )

    assert versions == ("0.9.0", "0.10.0")


def test_repeated_tool_registration_cannot_transfer_static_owner() -> None:
    registry = PluginRegistry()
    register_tool_classes(registry, "unit", tools=(_PingTool,), owner="plugin")
    register_tool_classes(registry, "unit", tools=(_PingTool,), owner="job")

    registry.unregister_owner("job")

    assert [tool.name for tool in registry.list_plugin_tools_for_owner("plugin")] == [
        "ping"
    ]


def test_a_shared_handle_still_loads_after_one_owner_leaves() -> None:
    registry = PluginRegistry()
    registry.handle_classes.bind_resolver(
        lambda package, reference: getattr(
            import_module(reference.module), reference.attribute
        )
    )
    declared = handle_class_spec(ApprovalRequestHandle)
    for owner in ("primitives", "im"):
        package = PluginModulePackage(
            name=PluginName(owner),
            content_digest=PluginContentDigest("d" * 64),
            root=Path(__file__).parent,
        )
        registry.register_tool_surface(
            PluginToolSurfaceDocument(
                module="",
                handles=(
                    declared.model_copy(
                        update={
                            "binding": declared.binding.model_copy(
                                update={"package": package}
                            )
                        }
                    ),
                ),
            ),
            owner=owner,
        )

    registry.unregister_owner("primitives")

    held = registry.handle_classes.resolve("ApprovalRequestHandle")
    assert held is ApprovalRequestHandle
    assert [
        spec.handle_type for spec in registry.list_plugin_handles_for_owner("im")
    ] == ["ApprovalRequestHandle"]


class _StubHook:
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    async def run(self, hook_input: object, /) -> HookResult:
        del hook_input
        return HookResult()


def test_list_plugin_tools_and_handles_for_owner_filters_by_owner() -> None:
    registry = PluginRegistry()
    register_tool_classes(registry, "unit", tools=(_PingTool,), owner="owner-a")
    register_tool_classes(registry, "unit", tools=(_SilentTool,), owner="owner-b")
    register_tool_classes(registry, "", handles=(IMSessionHandle,), owner="owner-a")

    owner_a_tools = registry.list_plugin_tools_for_owner("owner-a")
    assert {tool.name for tool in owner_a_tools} == {"ping"}
    assert registry.list_plugin_tools_for_owner("owner-b") != ()
    assert registry.list_plugin_tools_for_owner("owner-c") == ()

    owner_a_handles = registry.list_plugin_handles_for_owner("owner-a")
    assert {handle.handle_type for handle in owner_a_handles} == {
        IMSessionHandle.contract.handle_type
    }
    assert registry.list_plugin_handles_for_owner("owner-b") == ()


def test_list_plugin_hooks_for_owner_covers_every_phase_and_stops_at_unregister() -> (
    None
):
    registry = PluginRegistry()
    registry.hook_registry.register_hook(
        HookPhase.TOOL_PRE_USE,
        _StubHook("pre"),
        tool_names=frozenset({"ping"}),
        owner="owner-a",
    )
    registry.hook_registry.register_hook(
        HookPhase.TOOL_POST_USE,
        _StubHook("post"),
        owner="owner-a",
    )
    registry.hook_registry.register_hook(
        HookPhase.TOOL_PRE_USE,
        _StubHook("other"),
        owner="owner-b",
    )

    owner_a_bindings = registry.hook_registry.bindings_for_owner("owner-a")
    assert {(binding.phase, binding.hook_name) for binding in owner_a_bindings} == {
        (HookPhase.TOOL_PRE_USE, "pre"),
        (HookPhase.TOOL_POST_USE, "post"),
    }
    pre_binding = next(
        binding for binding in owner_a_bindings if binding.hook_name == "pre"
    )
    assert pre_binding.tool_names == frozenset({"ping"})
    assert registry.hook_registry.bindings_for_owner("owner-c") == ()

    registry.hook_registry.unregister_owner("owner-a")
    assert registry.hook_registry.bindings_for_owner("owner-a") == ()
    assert registry.hook_registry.bindings_for_owner("owner-b") != ()


def test_list_plugin_providers_for_owner_filters_by_owner() -> None:
    registry = PluginRegistry()
    owner_a_spec = ProviderSpec(
        name="owner-a-provider",
        provider_names=("owner-a-provider",),
        factory=lambda config, name: None,  # pragma: no cover - never invoked
    )
    owner_b_spec = ProviderSpec(
        name="owner-b-provider",
        provider_names=("owner-b-provider",),
        factory=lambda config, name: None,  # pragma: no cover - never invoked
    )
    registry.provider_registry.register(
        owner_a_spec, owner="owner-a", scope=INSTANCE_CONTRIBUTION_OWNER
    )
    registry.provider_registry.register(
        owner_b_spec, owner="owner-b", scope=INSTANCE_CONTRIBUTION_OWNER
    )

    assert {
        spec.name for spec in registry.provider_registry.specs_for_owner("owner-a")
    } == {"owner-a-provider"}
    assert registry.provider_registry.specs_for_owner("owner-c") == ()


class _OtherPingTool(_PingTool):
    contract = _PingTool.contract.model_copy(update={"description": "Another one."})


def _found(registry: PluginRegistry) -> set[str]:
    names = ("unit.ping", "unit.silent", "comms.session.attach")
    return {name for name in names if registry.resolve_callable_documentation(name)}


def test_a_callable_is_found_from_its_registration_to_its_release() -> None:
    registry = PluginRegistry()
    assert _found(registry) == set()
    register_tool_classes(registry, "unit", tools=(_PingTool,), owner="owner-a")
    assert _found(registry) == {"unit.ping"}
    register_tool_classes(registry, "unit", tools=(_SilentTool,), owner="owner-b")
    register_tool_classes(
        registry, "comms", handles=(IMSessionHandle,), owner="owner-b"
    )
    assert len(_found(registry)) == 3
    registry.unregister_owner("owner-a")
    assert "unit.ping" not in _found(registry)
    registry.unregister_owner("owner-b")
    assert _found(registry) == set()


def test_nothing_of_a_refused_surface_is_found() -> None:
    registry = PluginRegistry()
    register_tool_classes(registry, "unit", tools=(_PingTool,), owner="owner-a")
    before = registry.resolve_callable_documentation("unit.ping")
    with pytest.raises(ValueError, match="conflicting contracts"):
        register_tool_classes(
            registry, "unit", tools=(_SilentTool, _OtherPingTool), owner="owner-b"
        )
    assert _found(registry) == {"unit.ping"}
    assert registry.resolve_callable_documentation("unit.ping") == before
    registry.unregister_owner("owner-b")
    assert _found(registry) == {"unit.ping"}
