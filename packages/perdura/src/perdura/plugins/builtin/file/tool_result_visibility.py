"""``plugin.tool-file.tool_result`` visibility -- a successful show is one item.

MBX-010: a successful ``show`` of an image, a
PDF, text, or a Python value already reaches the Mailbox through its own fact
-- ``observation.show`` for a Python value, ``plugin.tool-file.shown`` for a
path or bytes -- so admitting the generic tool-result fact for that same call
repeats it. A show of a type the active model cannot attach publishes no such
fact, so its tool result stays. A directory listing is text, publishes no
shown fact, and is not a file show, so its tool result stays. A refused or
failed show carries no such fact either, so its tool result stays the sole
carrier of the failure.

The call is identified by the name the runtime records for the registered
``ShowTool``, read from its own contract. ``file.show`` and ``observation.show``
are kernel operation names inside that one call, never the recorded tool name.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_visibility import (
    MessageVisibilityCondition,
    MessageVisibilityContext,
)
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.plugins.builtin.file.driver import (
    is_directory_show_result,
    is_unattachable_show_result,
)
from perdura.plugins.builtin.file.file_ops import ShowTool


def admits_only_a_refused_or_failed_show(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    del context
    payload = revalidate_closed_frozen_model(
        message.data,
        model_type=PluginToolResultPayload,
        location="file.tool_result_visibility.admits_only_a_refused_or_failed_show",
    )
    if payload.tool_name != ShowTool.contract.qualified_name:
        return True
    if payload.result is None:
        return True
    value = payload.result.value
    return is_unattachable_show_result(value) or is_directory_show_result(value)


TOOL_FILE_TOOL_RESULT_ADMIT = MessageVisibilityCondition(
    predicate=admits_only_a_refused_or_failed_show,
    rule=(
        "Admits every plugin.tool-file.tool_result except a successful show "
        "whose content observation.show (a value) or plugin.tool-file.shown "
        "(a path or bytes) already carries. A successful show of a type the "
        "active model cannot attach publishes no such fact, so its tool result "
        "is admitted. A directory listing publishes no shown fact, so its tool "
        "result is admitted; that listing is text and is not a file show."
    ),
)

__all__ = ["TOOL_FILE_TOOL_RESULT_ADMIT", "admits_only_a_refused_or_failed_show"]
