"""The Plugin authoring result docs follow the public build-result model."""

from __future__ import annotations

from typing import get_type_hints

from perdura.plugins.builtin.plugin.docs import get_module_shape_docs
from perdura.plugins.builtin.plugin.plugin_tools import PluginPackageBuildResult


def test_plugin_pack_shape_documents_every_build_result_field() -> None:
    shapes = [
        shape
        for shape in get_module_shape_docs()
        if shape.name == "PluginPackageBuildResultDict"
    ]

    assert len(shapes) == 1
    documented = shapes[0].fields
    declared = tuple(get_type_hints(PluginPackageBuildResult))

    assert tuple(field.name for field in documented) == declared
    assert next(field for field in documented if field.name == "components").description
