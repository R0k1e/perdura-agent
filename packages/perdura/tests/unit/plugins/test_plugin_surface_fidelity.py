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


def test_a_plugin_declared_message_guide_is_observable_through_the_helper(
    standard_registry: PluginRegistry,
) -> None:
    """SHAPE-SCENARIO-005.

    `message_guide` is one of the surfaces the helper used to refuse. A guide a
    builtin declares therefore reached production and was invisible to every
    test built on this helper — not asserted-and-wrong, but unobservable.
    """

    contributions = standard_registry.message_guide_registry.registrations()

    assert contributions, (
        "location=test_plugin_surface_fidelity"
        "::test_a_plugin_declared_message_guide_is_observable_through_the_helper "
        "cause=no plugin-declared message guide reached the registry through the "
        "standard helper, so a contribution production installs cannot be "
        "observed by any test built on it "
        f"context=registrations={len(contributions)} "
        "expected=at least one declared guide contribution"
    )


def test_every_registered_guide_names_its_owner(
    standard_registry: PluginRegistry,
) -> None:
    """A contribution admitted by the helper carries the attribution production gives it.

    Admitting the surface is not enough on its own: a test that can see a
    contribution but not whose it is cannot check visibility scoping, which is
    what decides whether a guide fires for a given Task.
    """

    unattributed = tuple(
        registered
        for registered in standard_registry.message_guide_registry.registrations()
        if not registered.owner
    )

    assert unattributed == (), (
        "location=test_plugin_surface_fidelity"
        "::test_every_registered_guide_names_its_owner "
        "cause=a guide contribution reached the registry without an owner, so "
        "its visibility cannot be scoped to the Plugins a Task actually has "
        f"context=unattributed={[r.contribution.contributor_id for r in unattributed]!r} "
        "expected=every registration attributed to the Plugin that declared it"
    )
