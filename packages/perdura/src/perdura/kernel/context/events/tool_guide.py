"""State-determined next calls for the events.subscribe result surface.

Mirrors ``kernel/task/work_tool_guide.py``'s shape: a pure guide contributor
living in ``kernel/task`` rather than in the Events Plugin module, because
``perdura.kernel`` is not permitted to import ``perdura.plugins`` (the repository's
own enforced import contract) and the target Handle-method strings this
module renders need no import of the Plugin class that declares them --
``render_next_call_guide`` resolves them against the effective
``ToolDocsSnapshot`` by name alone, the same way ``man()`` does.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import PluginToolResultPayload

EVENTS_TOOL_RESULT = parse_message_name("plugin.tool-events.tool_result")


def events_subscribe_result_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """FLOW-CHAIN-002 (ACTION mode, second point).

    Bound to `plugin.tool-events.tool_result`, which reaches no mailbox of its
    own: `step.report` re-dispatches each of its rows through that same target.
    """

    if message.meta.name != EVENTS_TOOL_RESULT:
        return ()
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=PluginToolResultPayload,
        location="task.events_tool_guide.message.data",
    )
    return events_subscribe_payload_guide(payload, context)


def events_subscribe_payload_guide(
    payload: PluginToolResultPayload,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """The same rendering, over the payload rather than over the Message.

    A `step.report` row carries exactly the fields this body reads, so the
    report's guide calls it directly.
    The ``events.subscribe`` tool name is what scopes it; the Message name
    never contributed to the answer.
    """

    del payload, context
    return ()


__all__ = [
    "EVENTS_TOOL_RESULT",
    "events_subscribe_payload_guide",
    "events_subscribe_result_guide",
]
