"""Every builtin contribution that reaches the Agent states its injection rule.

A bare contributor id or provider name explains nothing to a reader of the
Plugin detail page. The rule is package content: it names where the
contribution reaches the Agent and when it is computed, and it is the only part
of a per-Step contribution that can be stated in advance.
"""

from __future__ import annotations

from functools import cache

from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.shell_runtime import default_shell_runtime_services
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.manager import PluginManager
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher


@cache
def _builtin_registry() -> PluginRegistry:
    """Load every builtin package with no surface restriction.

    The memory and message-guide surfaces only register when the loading
    context admits them, so a restricted context would make these assertions
    vacuously true.
    """

    registry = PluginRegistry()
    context = PluginContext(
        plugin_name="builtin",
        egress=host_configured_egress,
        registry=registry,
        driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        shell_runtime=default_shell_runtime_services(),
    )
    PluginManager(
        context,
        package_loader=builtin_plugin_package_snapshot,
    ).load_plugins()
    return registry


def test_every_builtin_guide_contribution_declares_its_injection_rule() -> None:
    registrations = _builtin_registry().message_guide_registry.registrations()

    assert registrations, "no builtin package registered a guide contribution"

    unexplained = [
        (registered.owner, registered.contribution.contributor_id)
        for registered in registrations
        if not registered.contribution.injection_rule.strip()
    ]

    assert unexplained == []


def test_a_guide_rule_says_more_than_its_own_identifier() -> None:
    """The rule must carry the trigger and what the contribution adds.

    A rule that only restates the contributor id or the target name would leave
    the page exactly as uninformative as it was before the field existed.
    """

    for registered in _builtin_registry().message_guide_registry.registrations():
        contribution = registered.contribution
        rule = contribution.injection_rule
        identity = f"{registered.owner} {contribution.contributor_id}"

        assert rule.strip() == rule, identity
        assert rule != contribution.contributor_id, identity
        assert rule != str(contribution.target), identity
        assert len(rule) > len(contribution.contributor_id) + len(
            str(contribution.target)
        ), identity


def test_every_builtin_memory_runtime_declares_its_injection_rule() -> None:
    providers = _builtin_registry().memory_providers

    assert providers, "no builtin package registered a memory runtime"

    for name, provider in providers.items():
        rule = provider.injection_rule

        assert rule.strip() == rule, name
        assert len(rule) > len(provider.name), name
