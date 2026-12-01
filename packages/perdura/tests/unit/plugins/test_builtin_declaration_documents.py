"""Every Builtin admits through the declaration-only ABI boundary."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.plugin.context import PluginRuntimeContext as RuntimeContextPort
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    gateway_metadata,
)
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.host_egress import HostConfiguredEgressPort
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.infra.plugin.manager import PluginPackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER


def _admitted_declarations(
    package: PluginPackage,
) -> tuple[PluginModulePackage, PluginDeclarationDocument]:
    digest = package.content_digest
    assert digest is not None
    identity = PluginModulePackage(
        name=package.manifest.name,
        content_digest=digest,
        root=package.root,
    )
    document = package.declarations
    assert document is not None
    assert document.content_digest == digest
    return identity, document


@pytest.mark.parametrize(
    "package",
    builtin_plugin_package_snapshot(),
    ids=lambda package: str(package.manifest.name),
)
def test_every_builtin_registration_produces_round_trippable_declaration_data(
    package: PluginPackage,
) -> None:
    identity, document = _admitted_declarations(package)
    restored = PluginDeclarationDocument.model_validate_json(document.model_dump_json())
    assert restored == document, {
        field: (getattr(document, field), getattr(restored, field))
        for field in PluginDeclarationDocument.model_fields
        if getattr(document, field) != getattr(restored, field)
    }
    assert restored.content_digest == identity.content_digest


@runtime_checkable
class _GatewayFactory(Protocol):
    def __call__(self, context: RuntimeContextPort) -> IMProviderSpec: ...


def _refuse_egress(endpoint: NetworkDestinationRequirement) -> HostConfiguredEgressPort:
    raise AssertionError(f"Gateway construction unexpectedly acquired {endpoint}")


@pytest.mark.parametrize(
    "package",
    tuple(
        package
        for package in builtin_plugin_package_snapshot()
        if str(package.manifest.name) in {"im", "email", "feishu", "telegram", "weixin"}
    ),
    ids=lambda package: str(package.manifest.name),
)
def test_gateway_factory_preserves_its_admitted_callback_inventory(
    package: PluginPackage,
) -> None:
    identity, document = _admitted_declarations(package)
    registry = PluginRegistry()
    context = PluginRuntimeContext(
        plugin_name=str(package.manifest.name),
        instance_key=None,
        implementations=PluginImplementations(
            module_loader=PLUGIN_MODULE_LOADER.load_module, package=identity
        ),
        gateway_specs=registry,
        egress_factory=_refuse_egress,
    )
    for declaration in document.gateways:
        factory = PLUGIN_MODULE_LOADER.resolve(identity, declaration.factory)
        assert isinstance(factory, _GatewayFactory)
        first, second = factory(context), factory(context)
        assert first is not second
        assert gateway_metadata(first) == declaration.metadata
        assert gateway_metadata(second) == declaration.metadata
