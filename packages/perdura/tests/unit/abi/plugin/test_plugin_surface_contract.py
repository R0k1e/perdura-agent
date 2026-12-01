"""The Plugin surface taxonomy is one ordered list, and that order is reading order."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.surfaces import PluginSurface, ordered_plugin_surfaces

_PAGE_OUTLINE: tuple[PluginSurface, ...] = (
    PluginSurface.TOOL,
    PluginSurface.SKILL,
    PluginSurface.MEMORY,
    PluginSurface.DATA_PLANE,
    PluginSurface.MESSAGE_GUIDE,
    PluginSurface.HOOK,
    PluginSurface.PROVIDER,
    PluginSurface.IM,
    PluginSurface.UI,
    PluginSurface.PORT,
    PluginSurface.CONFIG,
    PluginSurface.FILESYSTEM_PLANE,
)


def test_declaration_order_is_the_page_outline() -> None:
    assert tuple(PluginSurface) == _PAGE_OUTLINE


def test_declaration_order_is_not_alphabetical() -> None:
    """A `sorted()` over a StrEnum yields the alphabet, which is not this order.

    The distinction is load-bearing: every surface list a reader sees must be the
    enum's own order, so any ordering site that fell back to `sorted()` would
    silently discard the outline.
    """

    alphabetical = tuple(sorted(PluginSurface, key=str))
    assert alphabetical != _PAGE_OUTLINE


@given(st.sets(st.sampled_from(list(PluginSurface))))
def test_ordering_authority_yields_declaration_order(
    surfaces: set[PluginSurface],
) -> None:
    ordered = ordered_plugin_surfaces(frozenset(surfaces))

    assert frozenset(ordered) == frozenset(surfaces)
    assert len(ordered) == len(surfaces)
    assert ordered == tuple(surface for surface in _PAGE_OUTLINE if surface in surfaces)


def test_ordering_authority_places_memory_before_hook() -> None:
    """One concrete pair the alphabet would invert."""

    ordered = ordered_plugin_surfaces(
        frozenset({PluginSurface.HOOK, PluginSurface.MEMORY})
    )

    assert ordered == (PluginSurface.MEMORY, PluginSurface.HOOK)
