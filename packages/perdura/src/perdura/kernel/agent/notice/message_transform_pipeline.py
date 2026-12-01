"""Pure assembly of Message presentations and guide contributions."""

from __future__ import annotations

from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.message import EndpointMessageSource, Message
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.temporal import AgentVisibleTimestamp, render_iso_timestamp
from perdura.kernel.communication.message_sender import communication_item_authority
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)


def _visible_meta(
    message: Message,
    context: AgentViewContext,
) -> AgentVisibleMessageMeta:
    policy = (
        None
        if context.timezone_policy is None
        else TimezonePolicy.model_validate(context.timezone_policy)
    )
    return AgentVisibleMessageMeta(
        message_id=message.meta.id,
        name=message.meta.name,
        source=message.meta.source,
        sender_context_id=next(
            (
                binding.context_id
                for binding in context.endpoint_authorities
                if isinstance(message.meta.source, EndpointMessageSource)
                and binding.endpoint_id == message.meta.source.endpoint_id
            ),
            None,
        ),
        authority=communication_item_authority(message, context),
        at=AgentVisibleTimestamp(
            render_iso_timestamp(
                float(message.meta.at),
                timezone_name=(policy.user_timezone if policy is not None else None),
            )
        ),
        reply_to=message.meta.reply_to,
        caused_by=message.meta.caused_by,
    )


def _message_guides(
    message: Message,
    context: AgentViewContext,
    guide_registry: MessageGuideContributionRegistry,
    *,
    excluded_owners: frozenset[str],
) -> tuple[str, ...]:
    target = message.meta.name
    items: list[str] = []
    for registered in guide_registry.resolve(
        target,
        excluded_owners=excluded_owners,
    ):
        contribution = registered.contribution
        try:
            produced = contribution.contributor(message, context)
        except Exception as error:
            raise ValueError(
                "message_transform_pipeline:_group_guides contributor failed; "
                f"target={target!r} owner={registered.owner!r} "
                f"contributor_id={contribution.contributor_id!r} "
                f"message_id={message.meta.id!r} "
                f"cause={type(error).__qualname__}: {error}"
            ) from error
        if not isinstance(produced, tuple):
            raise ValueError(
                "message_transform_pipeline:_group_guides requires tuple output; "
                f"target={target!r} owner={registered.owner!r} "
                f"contributor_id={contribution.contributor_id!r} "
                f"message_id={message.meta.id!r} "
                f"actual_type={type(produced).__qualname__!r}"
            )
        for item in produced:
            if not isinstance(item, str) or not item.strip() or item != item.strip():
                raise ValueError(
                    "message_transform_pipeline:_group_guides requires non-empty "
                    "normalized strings; "
                    f"target={target!r} owner={registered.owner!r} "
                    f"contributor_id={contribution.contributor_id!r} "
                    f"message_id={message.meta.id!r} item={item!r}"
                )
            if item in items:
                raise ValueError(
                    "message_transform_pipeline:_group_guides rejects duplicate guide "
                    f"text; target={target!r} owner={registered.owner!r} "
                    f"contributor_id={contribution.contributor_id!r} "
                    f"message_id={message.meta.id!r} item={item!r}"
                )
            items.append(item)
    return tuple(items)


def run_message_presentation_pipeline(
    framed_messages: tuple[FramedMessage, ...],
    *,
    definitions: EffectiveMessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
    context: AgentViewContext,
    excluded_guide_owners: frozenset[str] = frozenset(),
) -> tuple[AgentVisibleMessage, ...]:
    """Project each canonical Message through presentation and guide authorities."""

    visible: list[AgentVisibleMessage] = []
    for schema_version, message in framed_messages:
        definitions.validate_payload(
            message.meta.name,
            schema_version,
            message.data,
        )
        presentation = definitions.resolve_presentation(message.meta.name)
        projection = presentation.projector(message, context)
        if projection is None:
            continue
        visible.append(
            AgentVisibleMessage(
                meta=_visible_meta(message, context),
                data=projection.data,
                guide=_message_guides(
                    message,
                    context,
                    guide_registry,
                    excluded_owners=excluded_guide_owners,
                ),
                media=projection.media,
            )
        )
    return tuple(visible)


__all__ = ["run_message_presentation_pipeline"]
