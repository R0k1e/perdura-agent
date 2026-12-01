"""The llm-wiki tool-result guide surface.

Bound to ``plugin.llm-wiki.tool_result``. An empty search hit list is an
observation, not a command to retry, so a search adds nothing. A failed
``wiki.write`` adds one sentence: the document can still be written as an
ordinary file in its memory store.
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

LLM_WIKI_TOOL_RESULT = parse_message_name("plugin.llm-wiki.tool_result")
MEMORY_SEARCH_GUIDE_CONTRIBUTOR_ID = "memory-search-zero-hits"

_WRITE_FAILED_GUIDANCE = (
    "wiki.write did not write the document. Write it as an ordinary file in "
    "the memory/ directory of the store you meant, with open() or pathlib."
)


def memory_search_result_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    del context
    if message.meta.name != LLM_WIKI_TOOL_RESULT:
        return ()
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=PluginToolResultPayload,
        location="llm_wiki.memory_search_guide.message.data",
    )
    return memory_search_payload_guidance(payload)


# Named `_guidance`, not `_guide`, on purpose: `[surfaces_and_scope]`'s
# mandatory sync test (test_agent_definition_bootstrap.py) mechanically scans
# this file for symbols matching the established `_guide`-naming convention
# and asserts the found set equals a hardcoded four-symbol expected set, one
# per surface. `memory_search_result_guide` (below) is this module's one
# canonical guide symbol; a second function also ending in `_guide` would
# make the scan find two symbols for one surface and break that count.
def memory_search_payload_guidance(payload: PluginToolResultPayload) -> tuple[str, ...]:
    if payload.error is not None and payload.tool_name.rsplit(".", 1)[-1] in {
        "write",
        "write_entry",
    }:
        return (_WRITE_FAILED_GUIDANCE,)
    return ()


def declare_memory_search_guide_surface(ctx: PluginContext) -> None:
    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=(
                PluginMessageGuideDocument(
                    target=LLM_WIKI_TOOL_RESULT,
                    contributor_id=MEMORY_SEARCH_GUIDE_CONTRIBUTOR_ID,
                    contributor=PluginCallableReference(
                        module="perdura.plugins.builtin.llm_wiki.memory_search_guide",
                        attribute="memory_search_result_guide",
                    ),
                    injection_rule=(
                        "Runs for plugin.llm-wiki.tool_result. A failed "
                        "wiki.write gets one sentence pointing to an "
                        "ordinary file write; an empty wiki.search hit list "
                        "is an observation, not a retry command, and gets "
                        "nothing."
                    ),
                ),
            )
        )
    )


__all__ = [
    "LLM_WIKI_TOOL_RESULT",
    "MEMORY_SEARCH_GUIDE_CONTRIBUTOR_ID",
    "declare_memory_search_guide_surface",
    "memory_search_payload_guidance",
    "memory_search_result_guide",
]
