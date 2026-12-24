"""Mailbox next-action guide for the row of an awaited web request.

Bound to ``plugin.tool-web.tool_result``. ``web.search`` / ``web.download``
share that Message name; this contributor fires only on the row that carries
a response, ``WebRequestHandle.get``. It reads the row's gist: a body that is
a file states ``content_path``, and an inline JSON body states ``json``.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.tool_result import PluginToolResultPayload

WEB_TOOL_RESULT = parse_message_name("plugin.tool-web.tool_result")
WEB_REQUEST_GUIDE_CONTRIBUTOR_ID = "web-request-kind"


def web_request_result_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    del context
    if message.meta.name != WEB_TOOL_RESULT:
        return ()
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=PluginToolResultPayload,
        location="web.request_guide.message.data",
    )
    return web_request_payload_guide(payload)


def web_request_payload_guide(payload: PluginToolResultPayload) -> tuple[str, ...]:
    del payload
    return ()


def declare_web_request_guide_surface(ctx: PluginContext) -> None:
    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=(
                PluginMessageGuideDocument(
                    target=WEB_TOOL_RESULT,
                    contributor_id=WEB_REQUEST_GUIDE_CONTRIBUTOR_ID,
                    contributor=PluginCallableReference(
                        module="perdura.plugins.builtin.web.request_guide",
                        attribute="web_request_result_guide",
                    ),
                    injection_rule=(
                        "Runs for a plugin.tool-web.tool_result fact whose "
                        "tool is WebRequestHandle.get. When the body is a "
                        "file, names content_path, reading it in code and "
                        "show(path=...), with page=1 for a PDF. When the "
                        "body is inline JSON, states that the API object is "
                        "the json key of the value awaiting the request returned. Other web "
                        "tools sharing this Message name, and an inline text "
                        "body, emit nothing."
                    ),
                ),
            )
        )
    )


__all__ = [
    "WEB_REQUEST_GUIDE_CONTRIBUTOR_ID",
    "WEB_TOOL_RESULT",
    "declare_web_request_guide_surface",
    "web_request_payload_guide",
    "web_request_result_guide",
]
