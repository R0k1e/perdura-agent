"""One pinned Tool-result definition factory admits the Context scope."""

from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.tool_result import build_plugin_tool_result_definition
from perdura.primitive.identities import PluginName


def test_tool_result_definition_preserves_requested_context_scope_and_payload():
    scope = MessageScope.CONTEXT
    definition = build_plugin_tool_result_definition(PluginName("example"), scope=scope)
    assert definition.scope is scope
    assert str(definition.name) == "plugin.example.tool_result"
    assert definition.schema_version == 1
