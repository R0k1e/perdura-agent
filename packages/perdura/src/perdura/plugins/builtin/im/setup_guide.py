"""State-determined next calls for provider setup results.

Each IM Plugin registers its own ``comms.<platform>.setup`` tools, so a
setup result is published under that Plugin's own tool-result Message name.
The Plugin declares this contribution against that name; the guide reads the
tool call itself, never the publisher.

The wait for an outstanding challenge is the session's own Handle: ``settle()`` returns the
Handle whose completion is the session ending, and one ``WorkItemHandle.wait`` over it
wakes the Run once.

The status strings are compared as strings on purpose. A setup result reports
members of ``IMSetupSessionState`` while an activation reports members of
the runtime profile status, and ``session_discovered`` belongs only to the
latter; the field is a union across two state machines, so no single enum can
validate it here.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginGatewayCallback,
    PluginGatewayMetadata,
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
)
from perdura.abi.plugin.gateway_setup_calls import (
    GatewaySetupMember,
    gateway_setup_platform,
    gateway_setup_tool,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.documentation_snapshot import (
    ToolDocsSnapshot,
    render_next_calls_guide,
)
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.primitive.identities import PluginName

# MBX-011/MBX-015: the completed/session_discovered branch does not name
# `IMConfiguredProfileHandle.activate_for_context`, a Handle this Run does not
# hold at that point (`IMSetupState` carries no live Handle across
# the tool-result JSON boundary). `comms.list_configured` is the real, resident
# module tool that returns the Handle the Agent can then call that method on.
_LIST_CONFIGURED_TARGET = "comms.list_configured"
_SETTLE_TARGET = "IMSetupHandle.settle"
_WORK_MODULE = "work"
_WORK_CREATE_TARGET = f"{_WORK_MODULE}.create"
# The passages of the outstanding-challenge guide that park on a WorkItem;
# a run that withdraws work settles the Handle and suspends.
_PARK_ON_A_WORK_ITEM = ", await item.wait(settled_handle) on a WorkItem you hold,"
_CREATE_A_WORK_ITEM = (
    " No open WorkItem exists yet to hold that wait: "
    "create one first, naming this interaction as its ref."
)
SETUP_GUIDE_TAUGHT_PASSAGES = (
    TaughtPassage(module=_WORK_MODULE, passage=_PARK_ON_A_WORK_ITEM),
    TaughtPassage(module=_WORK_MODULE, passage=_CREATE_A_WORK_ITEM),
)

_ACTIVATION_STATUSES = frozenset({"completed", "session_discovered"})
_OUTSTANDING_CHALLENGE_STATUSES = frozenset(
    {
        "waiting_for_scan",
        "waiting_for_user_input",
        "waiting_for_external_verification",
    }
)
_REFRESHABLE_STATUSES = frozenset({"expired", "cancelled"})
_FAILED_STATUS = "failed"


def _status_next_call_guide(
    tool_docs_snapshot: ToolDocsSnapshot,
    context: AgentViewContext,
    *,
    platform: str,
    status: str,
    session_id: str,
    message: str,
    recovery_code: str,
    challenge_login: bool,
) -> tuple[str, ...]:
    """Render the one next hop one platform's reported setup status permits.

    Shared by the immediate tool_result guide and the settled-Message guide:
    both project the same ``IMSetupSessionState`` vocabulary to the same next
    call, so the two triggers cannot diverge into different instructions for
    the same status. ``message`` and ``recovery_code`` are the two fields
    `IMSetupState`/`IMSetupSessionSettled` actually carry for a failed
    session (MBX-011); neither model has a ``last_error`` field.
    """

    if status in _ACTIVATION_STATUSES or status in _OUTSTANDING_CHALLENGE_STATUSES:
        return ()
    if status in _REFRESHABLE_STATUSES and not challenge_login:
        # A provider that logs in with supplied credentials has no challenge
        # to issue again, and its sessions refuse refresh.
        return render_next_calls_guide(
            tool_docs_snapshot,
            f"status='{status}' for {platform}; this provider has no login "
            "challenge to refresh, so begin a new setup session.",
            (gateway_setup_tool(platform, GatewaySetupMember.BEGIN),),
        )
    if status in _REFRESHABLE_STATUSES:
        # MBX-011: the refresh call requires session_id; the rendered
        # signature alone never carried the actual value to pass, so it is
        # stated here.
        return render_next_calls_guide(
            tool_docs_snapshot,
            f"status='{status}' for {platform}; refresh with session_id="
            f"{session_id!r} to start a new challenge.",
            (gateway_setup_tool(platform, GatewaySetupMember.REFRESH),),
        )
    if status != _FAILED_STATUS:
        return ()
    reason = f"status='{_FAILED_STATUS}' for {platform}"
    if message.strip():
        reason = f"{reason}: {message.strip()}"
    reason = (
        f"{reason}. Inspect the reported cause and setup inputs before beginning "
        "another setup session, or report the blocker."
    )
    return render_next_calls_guide(
        tool_docs_snapshot,
        reason,
        (gateway_setup_tool(platform, GatewaySetupMember.BEGIN),),
    )


def im_setup_next_call_guide(
    message: Message,
    context: AgentViewContext,
    *,
    challenge_login: bool,
) -> tuple[str, ...]:
    """Render one setup-state next hop from the validated IM tool-result.

    ``challenge_login`` is whether the Plugin's provider logs in through a
    challenge the Host can issue again; the Plugin states it from its own
    provider spec when it declares this guide.
    """

    if context.tool_docs_snapshot is None:
        return ()
    payload = revalidate_closed_frozen_model(
        message.data,
        model_type=PluginToolResultPayload,
        location="im.setup_guide.message.data",
    )
    if payload.result is None:
        return ()
    platform = gateway_setup_platform(payload.tool_name)
    if platform is None:
        return ()
    if not isinstance(payload.result.value, Mapping):
        return ()
    status = payload.result.value.get("status")
    if not isinstance(status, str):
        return ()
    session_id = payload.result.value.get("session_id")
    message_text = payload.result.value.get("message")
    recovery_code = payload.result.value.get("recovery_code")
    return _status_next_call_guide(
        context.tool_docs_snapshot,
        context,
        platform=platform,
        status=status,
        session_id=session_id if isinstance(session_id, str) else "",
        message=message_text if isinstance(message_text, str) else "",
        recovery_code=recovery_code if isinstance(recovery_code, str) else "",
        challenge_login=challenge_login,
    )


def challenge_setup_next_call_guide(
    message: Message, context: AgentViewContext
) -> tuple[str, ...]:
    return im_setup_next_call_guide(message, context, challenge_login=True)


def credential_setup_next_call_guide(
    message: Message, context: AgentViewContext
) -> tuple[str, ...]:
    return im_setup_next_call_guide(message, context, challenge_login=False)


def build_setup_guide_contribution(
    target: MessageName,
    *,
    challenge_login: bool,
) -> PluginMessageGuideDocument:
    """Declare the setup next-call guide for one Plugin's tool-result Message."""
    return PluginMessageGuideDocument(
        target=target,
        contributor_id="im-setup-next-call",
        contributor=PluginCallableReference(
            module="perdura.plugins.builtin.im.setup_guide",
            attribute=(
                "challenge_setup_next_call_guide"
                if challenge_login
                else "credential_setup_next_call_guide"
            ),
        ),
        injection_rule=(
            "Runs when this Plugin's tool_result Message for an "
            "comms.<platform>.setup.* call is projected to the Agent. Adds the "
            "one call the reported setup status permits next: "
            "comms.list_configured once the session completed or was "
            "discovered (the Run holds no configured-profile Handle yet), "
            "settling the session's own Handle and waiting on the returned "
            "one through the viewing Run's open WorkItem (or creating one "
            "first) while a challenge is outstanding, refresh with the "
            "session's own session_id once it expired or was cancelled when "
            "the provider has a login challenge and setup.begin when it has "
            "none, and "
            "a corrected setup.begin when it failed with a stated "
            "recovery_code. Adds nothing for any other status or for a "
            "non-setup call."
        ),
    )


def declare_setup_guide_surface(
    ctx: PluginContext,
    plugin: PluginName,
    spec: PluginGatewayMetadata,
) -> None:
    """Attach the setup next-call guide to this IM Plugin's tool results.

    Whether a session of this provider can be refreshed is read from ``spec``:
    a provider runs a login challenge exactly when it declares
    ``run_setup_session``.
    """
    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=(
                build_setup_guide_contribution(
                    parse_message_name(f"plugin.{plugin}.tool_result"),
                    challenge_login=(
                        PluginGatewayCallback.RUN_SETUP_SESSION in spec.runtime_methods
                    ),
                ),
            )
        )
    )


__all__ = [
    "SETUP_GUIDE_TAUGHT_PASSAGES",
    "build_setup_guide_contribution",
    "declare_setup_guide_surface",
    "im_setup_next_call_guide",
]
