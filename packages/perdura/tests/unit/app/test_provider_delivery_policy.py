from __future__ import annotations

import pytest
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.plugins.builtin.telegram.provider import build_provider_spec


def test_registry_resolves_exact_provider_owned_delivery_policy() -> None:
    registry = PluginRegistry()
    spec = build_provider_spec(host_configured_egress)
    registry.register_gateway(spec, owner="builtin:telegram", declared_by="telegram")

    assert registry.resolve_delivery_policy("telegram") is (spec.delivery_policy)
    with pytest.raises(ValueError):
        registry.resolve_delivery_policy("missing")


def test_registry_resolves_host_owned_dashboard_delivery_policy() -> None:
    registry = PluginRegistry()
    spec = build_dashboard_im_spec()
    registry.register_gateway(spec, owner="builtin:im", declared_by="im")

    assert registry.resolve_delivery_policy("dashboard") is spec.delivery_policy


def test_one_platform_admits_every_scope_of_its_own_declaring_package() -> None:
    """A package that binds Host capabilities still declares one gateway.

    Its spec closes over the egress it was handed, so two builds of the same
    declaration are never equal as values; activating the package at a second
    scope must still reach the same platform slot rather than a conflict.
    """

    registry = PluginRegistry()
    instance_spec = build_provider_spec(host_configured_egress)
    task_spec = build_provider_spec(host_configured_egress)
    assert instance_spec != task_spec

    registry.register_gateway(
        instance_spec, owner="instance:_instance:telegram:1.0.0", declared_by="telegram"
    )
    registry.register_gateway(
        task_spec, owner="task:task-1:telegram:1.0.0", declared_by="telegram"
    )

    assert registry.require_gateway_spec("telegram") is instance_spec


def test_a_second_package_cannot_claim_a_declared_platform() -> None:
    registry = PluginRegistry()
    registry.register_gateway(
        build_provider_spec(host_configured_egress),
        owner="builtin:telegram",
        declared_by="telegram",
    )

    with pytest.raises(ValueError, match="duplicate gateway 'telegram'"):
        registry.register_gateway(
            build_provider_spec(host_configured_egress),
            owner="builtin:impostor",
            declared_by="impostor",
        )
