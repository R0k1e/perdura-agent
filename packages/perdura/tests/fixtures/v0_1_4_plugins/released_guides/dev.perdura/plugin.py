"""A package that adds a sentence to the Messages an Agent reads."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declaration_document import (
    PluginMessageGuideDocument,
    PluginMessageGuideSurfaceDocument,
)
from perdura.abi.plugin.module_reference import PluginCallableReference

_TARGETS = (
    "communication.message_posted",
    "handle.ready",
    "step.write_receipt",
    "run.opening_brief",
    "work.item.created",
)


def _guide(message: Message, context: AgentViewContext) -> tuple[str, ...]:
    held = ", ".join(
        f"{name}={len(value) if isinstance(value, tuple) else 'set'}"
        for name in type(context).model_fields
        if (value := getattr(context, name)) not in (None, ())
    )
    return (f"GUIDE {message.meta.name} fields {sorted(message.data.model_fields_set)} context {held} END",)


def register(ctx: PluginContext) -> None:
    ctx.declare_message_guide_surface(
        PluginMessageGuideSurfaceDocument(
            contributions=tuple(
                PluginMessageGuideDocument(
                    target=parse_message_name(target),
                    contributor_id=f"released-{target.replace('.', '-').replace('_', '-')}",
                    contributor=PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="_guide"
                    ),
                    injection_rule="Runs on every such Message.",
                )
                for target in _TARGETS
            )
        )
    )
