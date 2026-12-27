from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol, runtime_checkable

import pytest
from helpers.instance_cache import instance_cache_for_tests
from helpers.plugin_validation import validate_plugin
from perdura.abi.plugin.context import PluginRuntimeContext as RuntimeCapabilities
from perdura.abi.plugin.declaration_document import gateway_metadata
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.host_services import SetupPluginSecretService
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.app.plugin_host.validation import RuleSeverity
from perdura.infra.plugin.abi_validation import enforce_abi_compatibility
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.plugin.package_root_store import PluginPackageRootStore

_EXAMPLES_ROOT = Path(__file__).resolve().parents[5] / "examples" / "plugins"
_HEX_COLOR_LITERAL = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@runtime_checkable
class _GatewayFactory(Protocol):
    def __call__(self, ctx: RuntimeCapabilities) -> IMProviderSpec: ...


@runtime_checkable
class _DriverFactory(Protocol):
    def __call__(self, ctx: RuntimeCapabilities) -> PluginKernelOpRegistrar: ...


def test_example_gateway_factory_keeps_typed_delivery_and_setup_contracts() -> None:
    package = build_canonical_plugin_package(_EXAMPLES_ROOT / "example_gateway")
    opened = PluginPackageRootStore(instance_cache_for_tests()).open(
        package, holds=None
    )
    document, identity = opened.declarations, opened.module
    assert document is not None
    (declaration,) = document.gateways
    factory = PLUGIN_MODULE_LOADER.resolve(identity, declaration.factory)
    assert isinstance(factory, _GatewayFactory)
    spec = factory(
        PluginRuntimeContext(
            plugin_name=str(package.manifest.name),
            instance_key=None,
            implementations=PluginImplementations(
                module_loader=PLUGIN_MODULE_LOADER.load_module
            ).for_package(identity),
            gateway_specs=PluginRegistry(),
        )
    )
    assert isinstance(spec, IMProviderSpec)
    assert (
        spec.delivery_policy.timeout_seconds
        == declaration.metadata.delivery_policy.timeout_seconds
    )
    assert tuple(field.key for field in spec.setup_fields) == (
        "token",
        "webhook_secret",
    )
    assert gateway_metadata(spec) == declaration.metadata


@pytest.mark.parametrize("example", ("example_config", "example_tool"))
async def test_example_configuration_is_read_from_its_runtime_owner(
    example: str,
) -> None:
    package = build_canonical_plugin_package(_EXAMPLES_ROOT / example)
    opened = PluginPackageRootStore(instance_cache_for_tests()).open(
        package, holds=None
    )
    document, identity = opened.declarations, opened.module
    assert document is not None
    (surface,) = document.tools
    (registrar,) = surface.kernel_op_registrars
    factory = PLUGIN_MODULE_LOADER.resolve(identity, registrar.factory)
    assert isinstance(factory, _DriverFactory)

    class Secrets:
        def __init__(self, configured: bool) -> None:
            self._configured = configured

        def resolve_secret_value(self, name: str | None) -> str | None:
            return (
                "test-owned-secret"
                if name is not None and self.secret_configured(name)
                else None
            )

        def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
            return {}

        def secret_configured(self, name: str) -> bool:
            return self._configured and name == "EXAMPLE_API_KEY"

    def owner(configured: bool) -> PluginKernelOpRegistrar:
        context = PluginRuntimeContext(
            plugin_name=str(package.manifest.name),
            instance_key=None,
            implementations=PluginImplementations(
                module_loader=PLUGIN_MODULE_LOADER.load_module
            ).for_package(identity),
            gateway_specs=PluginRegistry(),
            secret_service=SetupPluginSecretService(Secrets(configured)),
        )
        driver = factory(context)
        assert isinstance(driver, PluginKernelOpRegistrar)
        return driver

    configured = owner(True)
    unconfigured = owner(False)
    expected = (
        {"api_key_configured": True, "region_configured": False}
        if example == "example_config"
        else {"configured": True}
    )
    expected_empty = {key: False for key in expected}
    assert await configured.ops()[0].provider({}, object()) == expected
    assert await unconfigured.ops()[0].provider({}, object()) == expected_empty
    assert await configured.ops()[0].provider({}, object()) == expected


def test_all_plugin_examples_are_canonical_portable_artifacts() -> None:
    example_roots = tuple(
        path.parent for path in sorted(_EXAMPLES_ROOT.glob("*/plugin.json"))
    )

    assert tuple(path.name for path in example_roots) == (
        "example_api",
        "example_config",
        "example_filesystem_plane",
        "example_gateway",
        "example_hook",
        "example_memory",
        "example_provider",
        "example_skill",
        "example_tool",
        "example_ui",
    )
    for root in example_roots:
        package = build_canonical_plugin_package(root)
        assert (
            package.manifest.schema_url
            == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
        )
        enforce_abi_compatibility(package.manifest, origin=str(root))
        assert package.content == build_canonical_plugin_package(root).content
        violations = validate_plugin(root)
        assert (
            tuple(
                violation
                for violation in violations
                if violation.severity is RuleSeverity.ERROR
            )
            == ()
        )


def test_example_ui_dashboard_links_the_host_theme_and_avoids_hardcoded_color() -> None:
    """`example_ui` is the worked example of the plugin-authoring UI guidance
    (link the host theme, then compose its tokens and classes for shared styles); if the example itself hardcodes colours, that is what
    gets copied."""

    dashboard_html = (
        _EXAMPLES_ROOT / "example_ui" / "dashboard" / "index.html"
    ).read_text(encoding="utf-8")
    assert (
        '<link rel="stylesheet" href="/dashboard/plugin-ui/theme.css"' in dashboard_html
    )
    assert _HEX_COLOR_LITERAL.search(dashboard_html) is None
