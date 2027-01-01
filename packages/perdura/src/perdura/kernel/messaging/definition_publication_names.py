"""Single authority for MessageDefinition publication Message names."""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name

RUN_ADMITTED = parse_message_name("run.admitted")
INFERENCE_ADMITTED = parse_message_name("inference.admitted")
CONTEXT_PLUGIN_BOUND = parse_message_name("context.plugin_bound")
INSTANCE_PLUGIN_BOUND = parse_message_name("instance.plugin_bound")

__all__ = [
    "CONTEXT_PLUGIN_BOUND",
    "INFERENCE_ADMITTED",
    "INSTANCE_PLUGIN_BOUND",
    "RUN_ADMITTED",
]
