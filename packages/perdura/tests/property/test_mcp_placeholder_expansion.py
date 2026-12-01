from __future__ import annotations

from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st
from perdura.plugins.builtin.mcp.runtime_settings import expand_mcp_placeholder


@given(st.text(min_size=0, max_size=200))
def test_placeholder_expansion_does_not_reinterpret_unrelated_text(value: str) -> None:
    plugin_root = Path("/absolute/plugin-root")
    plugin_data = Path("/absolute/plugin-data")
    expanded = expand_mcp_placeholder(
        value,
        plugin_root=plugin_root,
        plugin_data=plugin_data,
    )

    expected = value.replace("${PLUGIN_ROOT}", str(plugin_root)).replace(
        "${PLUGIN_DATA}", str(plugin_data)
    )
    assert expanded == expected


@given(st.text(min_size=0, max_size=100))
def test_placeholder_expansion_is_not_recursive(value: str) -> None:
    plugin_root = Path(value)
    plugin_data = Path("/absolute/data")
    expanded = expand_mcp_placeholder(
        "${PLUGIN_ROOT}",
        plugin_root=plugin_root,
        plugin_data=plugin_data,
    )

    assert expanded == str(plugin_root)
