"""A test double admits the Plugin surfaces production admits.

`load_plugins` passes `allowed_surfaces=None`, which `PluginContext` reads as
"no restriction" — every declared surface is admitted. A helper that pins the
set narrower builds a registry describing a Perdura that does not exist, and the
layer built on it cannot observe what production installs.

These tests state that equivalence directly, against the registry rather than
against any one plugin, so a builtin that later moves its declarations does not
make them pass vacuously.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry


@pytest.fixture(scope="module")
def standard_registry() -> PluginRegistry:
    """Register every builtin once for this module.

    Standard registration loads every builtin package, which is expensive
    enough that repeating it per test dominates the module's runtime. The
    registry is only read here, so one registration serves every assertion.
    """

    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="surface-fidelity",
            registry=registry,
        )
    )
    return registry


def test_a_plugin_declared_memory_runtime_is_observable_through_the_helper(
    standard_registry: PluginRegistry,
) -> None:
    """Memory registers only when the loading context admits its surface."""

    assert standard_registry.memory_providers
