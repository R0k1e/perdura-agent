"""What an empty configured-profile listing permits the Agent to call next.

``comms.list_configured`` is registered by the IM Plugin alone, so its result is
published under ``plugin.im.tool_result`` and this contribution is declared
against that one name. The reported failure this answers is an Agent that read
an empty list, concluded the runtime exposed no mailbox transport, and repeated
that conclusion for the rest of the run while ``comms.email.setup.begin`` was
registered and callable the whole time. An empty handle collection carries no
Handle, so the only thing that can travel with it is the guide on the
tool-result fact that call publishes.

The platforms named are read from the live docs snapshot rather than listed
here: a platform is offered exactly when its own Plugin registered an
``comms.<platform>.setup.begin`` tool the Agent can reach.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
)
from perdura.abi.plugin.gateway_setup_calls import (
    GatewaySetupMember,
    gateway_setup_platform,
    gateway_setup_tool,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    plugin_tool_result_message_name,
)
from perdura.abi.tool.documentation_snapshot import (
    render_next_call_guide,
)
from perdura.plugins.builtin.im.im import ListConfiguredTool

IM_TOOL_RESULT_MESSAGE: MessageName = plugin_tool_result_message_name(plugin_name("im"))

LIST_CONFIGURED_TOOL_NAME = (
    f"{ListConfiguredTool.__perdura_builtin_tool_module__}."
    f"{ListConfiguredTool.contract.name}"
)


def im_no_configured_profile_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Name every onboarding call an empty configured-profile result permits."""

    if context.tool_docs_snapshot is None:
        return ()
    if message.meta.name != IM_TOOL_RESULT_MESSAGE:
        return ()
    payload = revalidate_closed_frozen_model(
        message.data,
        model_type=PluginToolResultPayload,
        location="im.configured_profile_guide.message.data",
    )
    if payload.result is None:
        return ()
    if payload.tool_name != LIST_CONFIGURED_TOOL_NAME:
        return ()
    listed = payload.result.value
    if not isinstance(listed, list):
        return ()
    if listed:
        return ()
    return tuple(
        rendered
        for platform, target in _registered_setup_begin_calls(context)
        for rendered in render_next_call_guide(
            context.tool_docs_snapshot, target, _no_profile_reason(platform)
        )
    )


def _no_profile_reason(platform: str) -> str:
    return (
        f"{LIST_CONFIGURED_TOOL_NAME}() returned no configured profile. That "
        "reports this instance's saved profiles, not whether "
        f"{platform} is supported: create the {platform} profile from this "
        "Context under an explicit name, then connect it by that name."
    )


def _registered_setup_begin_calls(
    context: AgentViewContext,
) -> tuple[tuple[str, str], ...]:
    snapshot = context.tool_docs_snapshot
    if snapshot is None:
        return ()
    begin = GatewaySetupMember.BEGIN
    calls: list[tuple[str, str]] = []
    for tool in snapshot.tool_specs:
        platform = gateway_setup_platform(tool.qualified_name)
        if platform is None:
            continue
        if tool.qualified_name != gateway_setup_tool(platform, begin):
            continue
        calls.append((platform, tool.qualified_name))
    return tuple(sorted(calls))


def build_no_configured_profile_contribution() -> PluginMessageGuideDocument:
    """Declare the empty-listing guide for the IM Plugin's tool-result Message."""

    return PluginMessageGuideDocument(
        target=IM_TOOL_RESULT_MESSAGE,
        contributor_id="im-no-configured-profile",
        contributor=PluginCallableReference(
            module="perdura.plugins.builtin.im.configured_profile_guide",
            attribute="im_no_configured_profile_guide",
        ),
        injection_rule=(
            "Runs when the plugin.im.tool_result Message for an "
            "comms.list_configured call is projected to the Agent and that call "
            "returned no profile. Adds one line per registered "
            "comms.<platform>.setup.begin callable, each carrying that callable's "
            "current signature, stating that an empty result reports this "
            "instance's saved profiles rather than provider support. Adds "
            "nothing when any profile was returned, and nothing for any other "
            "IM call."
        ),
    )


def declare_configured_profile_guide_surface(ctx: PluginContext) -> None:
    """Attach the configured-profile guides to the IM Plugin's own tool results."""

    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=(build_no_configured_profile_contribution(),)
        )
    )


__all__ = [
    "IM_TOOL_RESULT_MESSAGE",
    "LIST_CONFIGURED_TOOL_NAME",
    "build_no_configured_profile_contribution",
    "declare_configured_profile_guide_surface",
    "im_no_configured_profile_guide",
]
