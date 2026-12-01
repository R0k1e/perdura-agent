"""Pure canonical Message ingress for one frozen agent context."""

from __future__ import annotations

from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDefinition,
)
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    MessagePresentation,
)
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import MessageId, SchemaVersion


def _validate_definition(definition: object) -> AgentDefinition:
    if not isinstance(definition, AgentDefinition):
        raise ValueError(
            "agent_context_assembler.py:_validate_definition: expected a validated "
            "AgentDefinition; "
            f"actual_type={type(definition).__module__}.{type(definition).__qualname__}"
        )
    definition_data = definition.model_dump(mode="python", round_trip=True)
    return AgentDefinition.model_validate(definition_data)


def _validate_context(context: object) -> AgentViewContext:
    if not isinstance(context, AgentViewContext):
        raise ValueError(
            "agent_context_assembler.py:_validate_context: expected a validated "
            "AgentViewContext; "
            f"actual_type={type(context).__module__}.{type(context).__qualname__}"
        )
    return AgentViewContext(
        viewer_role=context.viewer_role,
        handle_names=context.handle_names,
        bounded_parent_previews=context.bounded_parent_previews,
        delivery_model_disclosures=context.delivery_model_disclosures,
        im_activation_user_actions=context.im_activation_user_actions,
        media_budget=context.media_budget,
        timezone_policy=context.timezone_policy,
        tool_docs_snapshot=context.tool_docs_snapshot,
        endpoint_authorities=context.endpoint_authorities,
        viewer_endpoint_id=context.viewer_endpoint_id,
        requester_endpoint_id=context.requester_endpoint_id,
        work_item_goals=context.work_item_goals,
        handle_results=context.handle_results,
    )


def _validate_registry(
    definitions: object,
) -> EffectiveMessageDefinitionRegistry:
    if not isinstance(definitions, EffectiveMessageDefinitionRegistry):
        raise ValueError(
            "agent_context_assembler.py:_validate_registry: expected "
            "EffectiveMessageDefinitionRegistry; "
            f"actual_type={type(definitions).__module__}.{type(definitions).__qualname__}"
        )
    return definitions


def _validate_frame_shape(
    framed_messages: object,
) -> tuple[FramedMessage, ...]:
    if not isinstance(framed_messages, tuple):
        raise ValueError(
            "agent_context_assembler.py:_validate_frame_shape: framed_messages "
            "must be an ordered tuple of (SchemaVersion, Message) frames; "
            f"actual_type={type(framed_messages).__module__}."
            f"{type(framed_messages).__qualname__}"
        )
    validated_frames: list[FramedMessage] = []
    for index, frame in enumerate(framed_messages):
        if not isinstance(frame, tuple) or len(frame) != 2:
            raise ValueError(
                "agent_context_assembler.py:_validate_frame_shape: expected one "
                "(SchemaVersion, Message) tuple; "
                f"index={index} actual_type={type(frame).__module__}."
                f"{type(frame).__qualname__}"
            )
        schema_version, message = frame
        if isinstance(schema_version, bool) or not isinstance(schema_version, int):
            raise ValueError(
                "agent_context_assembler.py:_validate_frame_shape: expected positive "
                f"SchemaVersion; index={index} actual={schema_version!r}"
            )
        validated_version = SchemaVersion(schema_version)
        if validated_version < 1:
            raise ValueError(
                "agent_context_assembler.py:_validate_frame_shape: expected positive "
                f"SchemaVersion; index={index} actual={schema_version!r}"
            )
        if not isinstance(message, Message):
            raise ValueError(
                "agent_context_assembler.py:_validate_frame_shape: expected canonical "
                "Message in frame; "
                f"index={index} actual_type={type(message).__module__}."
                f"{type(message).__qualname__}"
            )
        validated_frames.append((validated_version, message))
    return tuple(validated_frames)


def _input_positions(
    framed_messages: tuple[FramedMessage, ...],
) -> dict[MessageId, int]:
    positions: dict[MessageId, int] = {}
    for index, (_schema_version, message) in enumerate(framed_messages):
        message_id = message.meta.id
        if message_id in positions:
            raise ValueError(
                "agent_context_assembler.py:_input_positions: duplicate input "
                f"MessageId; message_id={message_id!r} first_position="
                f"{positions[message_id]} duplicate_position={index}"
            )
        positions[message_id] = index
    return positions


def _validated_frame(
    frame: FramedMessage,
    *,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[FramedMessage, MessagePresentation | None]:
    schema_version, message = frame
    definitions.resolve(message.meta.name, schema_version)
    validated_payload = definitions.validate_payload(
        message.meta.name,
        schema_version,
        message.data,
    )
    validated_meta = MessageMeta.model_validate(
        message.meta.model_dump(mode="python", round_trip=True)
    )
    validated_message = Message(meta=validated_meta, data=validated_payload)
    presentation = (
        definitions.resolve_presentation(message.meta.name)
        if definitions.has_presentation(message.meta.name)
        else None
    )
    return (schema_version, validated_message), presentation


def _partition_index(
    presentation: MessagePresentation,
    partition_presentations: list[MessagePresentation],
) -> int:
    for index, candidate in enumerate(partition_presentations):
        if candidate is presentation:
            return index
    return len(partition_presentations)


def _visible_partitions(
    framed_messages: tuple[FramedMessage, ...],
    *,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[tuple[FramedMessage, ...], ...]:
    partition_presentations: list[MessagePresentation] = []
    partition_frames: list[list[FramedMessage]] = []
    for frame in framed_messages:
        validated_frame, presentation = _validated_frame(frame, definitions=definitions)
        if presentation is None:
            continue
        index = _partition_index(presentation, partition_presentations)
        if index == len(partition_presentations):
            partition_presentations.append(presentation)
            partition_frames.append([validated_frame])
            continue
        partition_frames[index].append(validated_frame)
    return tuple(tuple(frames) for frames in partition_frames)


def _merge_by_earliest_source(
    partitions: tuple[tuple[AgentVisibleMessage, ...], ...],
    *,
    input_positions: dict[MessageId, int],
) -> tuple[AgentVisibleMessage, ...]:
    positioned: list[tuple[int, AgentVisibleMessage]] = []
    claimed_positions: set[int] = set()
    for partition in partitions:
        for visible in partition:
            validated_visible = AgentVisibleMessage(
                meta=visible.meta,
                data=visible.data,
                guide=visible.guide,
                media=visible.media,
            )
            source_id = validated_visible.meta.message_id
            position = input_positions.get(source_id)
            if position is None:
                raise ValueError(
                    "agent_context_assembler.py:_merge_by_earliest_source: "
                    "projected foreign MessageId; "
                    f"message_id={source_id!r} input_ids={tuple(input_positions)!r}"
                )
            if position in claimed_positions:
                raise ValueError(
                    "agent_context_assembler.py:_merge_by_earliest_source: "
                    "projected outputs have the same source position; "
                    f"position={position} message_id={source_id!r}"
                )
            claimed_positions.add(position)
            positioned.append((position, validated_visible))
    positioned.sort(key=lambda item: item[0])
    return tuple(visible for _position, visible in positioned)


def assemble_agent_context(
    definition: AgentDefinition,
    data_plane: AgentDataPlane,
    framed_messages: tuple[FramedMessage, ...],
    definitions: EffectiveMessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
    context: AgentViewContext,
    excluded_guide_owners: frozenset[str] = frozenset(),
) -> AgentContext:
    """Validate, dispatch, and merge one complete canonical agent context."""

    validated_definition = _validate_definition(definition)
    validated_frames = _validate_frame_shape(framed_messages)
    input_positions = _input_positions(validated_frames)
    validated_definitions = _validate_registry(definitions)
    validated_context = _validate_context(context)
    visible_frame_partitions = _visible_partitions(
        validated_frames,
        definitions=validated_definitions,
    )
    projected_partitions = tuple(
        run_message_presentation_pipeline(
            partition,
            definitions=validated_definitions,
            guide_registry=guide_registry,
            context=validated_context,
            excluded_guide_owners=excluded_guide_owners,
        )
        for partition in visible_frame_partitions
    )
    visible_messages = _merge_by_earliest_source(
        projected_partitions,
        input_positions=input_positions,
    )
    return AgentContext(
        definition=validated_definition,
        data_plane=data_plane,
        visible_messages=visible_messages,
    )


__all__ = ["assemble_agent_context"]
