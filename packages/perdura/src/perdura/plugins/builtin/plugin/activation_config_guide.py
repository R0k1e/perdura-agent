"""A failed activation's missing-config guide, owned by the builtin plugin package."""

from __future__ import annotations

import re

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.documentation_snapshot import render_next_calls_guide

# A failed activation names configure: PluginRequiredConfigMissingError
# (infra/plugin/manager.py) is the one activation failure this package can
# actually recover from with one more call, and its sentence is the fixed
# producer text `_missing_config_sentence` writes -- a stable format this
# package also owns, not third-party prose. Matching it is a deliberate,
# narrow coupling to that one producer's output, not a general parser: any
# other activation failure (an import error, a bad manifest, a raised
# exception from the package's own `register`) states its own agent_sentence
# in the body and gets no guide here, because there is no single further
# call that reliably resolves it.
_MISSING_CONFIG_SENTENCE = re.compile(
    r"^Plugin '(?P<name>[^']+)' is missing required configuration "
    r"fields?:? '(?P<first_field>[^']+)'"
)


def plugin_activation_config_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Name ``workspace.plugins.configure`` when activation failed on missing config.

    Fires only when the tool result's own error carries
    ``exception_type == "PluginRequiredConfigMissingError"`` (set by
    ``PluginManager`` before any package callback ran) and its
    ``agent_sentence`` matches that producer's fixed wording -- from which
    the plugin name and the first missing field are read to name the call,
    consistent with the body already stating the same sentence.
    """

    payload = revalidate_closed_frozen_model(
        message.data,
        model_type=PluginToolResultPayload,
        location="plugin_activation_config_guide.payload",
    )
    error = payload.error
    if error is None or error.code != "plugin_activation_failed":
        return ()
    details = error.details
    if not isinstance(details, dict) or details.get("exception_type") != (
        "PluginRequiredConfigMissingError"
    ):
        return ()
    match = _MISSING_CONFIG_SENTENCE.match(error.agent_sentence)
    if match is None:
        return ()
    return render_next_calls_guide(
        context.tool_docs_snapshot,
        f"Activation was refused for missing configuration; "
        f"{match['first_field']!r} is one required field.",
        ("workspace.plugins.configure",),
        receiver=f"the {match['name']!r} Plugin",
    )


__all__ = ["plugin_activation_config_guide"]
