"""File tool plugin.

CAT-004: `show` is a bare top-level primitive -- the one member of its group verified
safe to flatten (single tool, no other name="show" registration anywhere in the builtin
tree). The `file` module itself dissolves: it owned exactly one file-inspection tool, so
once that tool is bare there is no longer a module left to document.
"""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import (
    MessagePresentationRegistration,
)
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
    kernel_registrar_document,
)
from perdura.abi.plugin.file_shown import FILE_SHOWN
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.plugins.builtin.file.docs import get_show_shape_docs
from perdura.plugins.builtin.file.driver import FileDriver
from perdura.plugins.builtin.file.file_ops import ShowTool
from perdura.plugins.builtin.file.shown_message import (
    build_file_shown_definition,
    build_file_shown_presentation_registration,
)
from perdura.plugins.builtin.file.tool_result_visibility import (
    TOOL_FILE_TOOL_RESULT_ADMIT,
)
from perdura.plugins.tool._module_plugin import (
    register_builtin_top_level_tools,
)


def register(ctx: PluginContext) -> None:
    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=(
                PluginMessageGuideDocument(
                    target=FILE_SHOWN,
                    contributor_id="truncated-file-show",
                    contributor=PluginCallableReference(
                        module="shown_message", attribute="file_shown_guide"
                    ),
                    injection_rule="A truncated text show explains its page and continuation.",
                ),
            )
        )
    )
    register_builtin_top_level_tools(
        ctx,
        tools=(ShowTool,),
        top_level_shape_docs=(("show", get_show_shape_docs()),),
        kernel_op_registrars=(
            kernel_registrar_document(
                PluginCallableReference(
                    module="factories", attribute="build_file_driver"
                ),
                FileDriver.operation_declarations(),
            ),
        ),
    )


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    plugin_name("tool-file"), scope=MessageScope.CONTEXT
)

_MESSAGE_DEFINITION_1 = build_file_shown_definition(scope=MessageScope.CONTEXT)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return tuple(
        definition.model_copy(update={"scope": scope})
        for definition in (
            _MESSAGE_DEFINITION_0,
            _MESSAGE_DEFINITION_1,
        )
    )


_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(
    plugin_name("tool-file"),
    admit=TOOL_FILE_TOOL_RESULT_ADMIT,
)

_MESSAGE_PRESENTATION_1 = build_file_shown_presentation_registration()


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (
        _MESSAGE_PRESENTATION_0,
        _MESSAGE_PRESENTATION_1,
    )
