"""One Provider message the Agent runtime sends, and a retained call's replay.

This module holds the pieces that build a replayed call and its result, so
`render_agent_provider_messages` stays the one projection while this module
holds the message shape it projects into.
"""

from __future__ import annotations

import json
from enum import StrEnum, unique
from itertools import pairwise
from typing import NamedTuple, Self

from perdura.abi.json import JsonObject
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelReasoningContinuity,
    ModelToolCall,
)
from perdura.kernel.context.context_sections import MEDIA_CHARS
from perdura.kernel.execution.agent_prompt_media import (
    PromptContentSegment,
    interleaved_user_content,
)
from perdura.kernel.execution.agent_prompt_segments import AgentGenerationTurn
from perdura.kernel.execution.step_decision import executed_call
from perdura.primitive.identities import StepSeq
from pydantic import BaseModel, ConfigDict, model_validator


@unique
class AgentProviderRole(StrEnum):
    """Closed roles in the Agent-visible Provider conversation."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class AgentProviderMessage(BaseModel):
    """One exact role/content pair sent by the Agent runtime.

    `content` collapses to the exact `str` rendered today for every message
    whose turn carries no media -- byte-identical, no behavior change. When
    the turn carries media, `content` is an ordered tuple walking mailbox
    order: a leading text block, then `[text for item][media_ref for that
    item if any]`, so each shown image sits next to its filename line.

    An assistant message may carry the one call its Step made, and a `tool`
    message answers that call by id with the call's result, which always
    states at least its outcome. An assistant reply can be empty, including
    one carried into an in-Step format correction.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: AgentProviderRole
    content: str | tuple[JsonObject, ...]
    # The producing completion's own captured value, verbatim; None absent one.
    reasoning_continuity: ModelReasoningContinuity | None = None
    tool_calls: tuple[ModelToolCall, ...] = ()
    tool_call_id: str | None = None

    @model_validator(mode="after")
    def _require_a_paired_shape(self) -> Self:
        if self.tool_calls and self.role is not AgentProviderRole.ASSISTANT:
            raise ValueError(
                "AgentProviderMessage: only an assistant message carries "
                f"tool_calls; role={self.role.value!r}"
            )
        if (self.tool_call_id is not None) != (self.role is AgentProviderRole.TOOL):
            raise ValueError(
                "AgentProviderMessage: a tool message, and only a tool "
                f"message, names the call it answers; role={self.role.value!r} "
                f"tool_call_id={self.tool_call_id!r}"
            )
        if not self.content and self.role is not AgentProviderRole.ASSISTANT:
            raise ValueError(
                "AgentProviderMessage: content must be non-empty unless the "
                f"message is an assistant reply; role={self.role.value!r}"
            )
        return self


def required_reasoning(
    completion: ModelCompletion, *, replay_call: bool = False
) -> ModelReasoningContinuity | None:
    """Keep only native fields a shipped provider requires for valid requests."""
    continuity = completion.reasoning_continuity
    if continuity is None or not isinstance(continuity.items, list):
        return None
    # DeepSeek requires reasoning_content on all retained assistant messages
    # when tools are present, even across new USER messages and corrections:
    # https://api-docs.deepseek.com/guides/thinking_mode/#tool-calls
    items = [
        {"reasoning_content": item["reasoning_content"]}
        for item in continuity.items
        if isinstance(item, dict) and isinstance(item.get("reasoning_content"), str)
    ]
    if replay_call and completion.tool_calls:
        for item in continuity.items:
            if isinstance(item, dict) and (
                item.get("type") in {"thinking", "redacted_thinking"}
                or isinstance(item.get("thinking_blocks"), list)
            ):
                items.append(dict(item))
    return (
        ModelReasoningContinuity(model_id=continuity.model_id, items=items)
        if items
        else None
    )


class ObservationParts(NamedTuple):
    """One Step's recorded observation: its text, items and media."""

    content: str
    segments: tuple[PromptContentSegment, ...]
    media: tuple[MediaRefBlock, ...]


NO_OBSERVATION = ObservationParts(content="", segments=(), media=())


def joined_message_text(*parts: str) -> str:
    """Join one user message's parts, skipping an empty one."""
    return "\n\n".join(part for part in parts if part)


def turn_user_content(
    *,
    prefix: str,
    turn: AgentGenerationTurn,
    observation: ObservationParts,
) -> str | tuple[JsonObject, ...]:
    """One retained turn's user message: prefix, mailbox, then observation."""

    text = joined_message_text(prefix, turn.mailbox_content, observation.content)
    return interleaved_user_content(
        prefix,
        turn.mailbox_segments,
        observation.segments,
        text=text,
        media=(*turn.mailbox_media, *observation.media),
    )


def append_completion(
    messages: list[AgentProviderMessage],
    completion: ModelCompletion | None,
) -> None:
    """Append a turn's completion as text, the form a call not replayed takes."""

    # A forced native tool call legitimately carries no text; when that call
    # is not replayed, the turn has nothing to send and is skipped entirely.
    if completion is None:
        return
    content = completion.content
    call = executed_call(completion)
    if call is not None:
        code = call.arguments.get("code")
        if isinstance(code, str):
            content = joined_message_text(content, f"```python\n{code}\n```")
    if not content:
        return
    messages.append(
        AgentProviderMessage(
            role=AgentProviderRole.ASSISTANT,
            content=content,
            reasoning_continuity=required_reasoning(completion),
        )
    )


def replayed_call_text(call: ModelToolCall) -> str:
    """The one serialization of a replayed call's arguments.

    The adapters' OpenAI-chat `function.arguments` string and every size
    measurement read this, so the characters counted are the characters sent.
    """

    return json.dumps(call.arguments, ensure_ascii=False)


def request_chars(messages: tuple[AgentProviderMessage, ...]) -> int:
    """The characters messages add to a request: text, images and call arguments."""

    # Consecutive user messages can share one provider message.
    joins = sum(
        a.role == b.role == AgentProviderRole.USER for a, b in pairwise(messages)
    )
    return joins + sum(
        (
            len(message.content)
            if isinstance(message.content, str)
            else sum(
                len(str(block["text"])) if "text" in block else MEDIA_CHARS
                for block in message.content
            )
        )
        + sum(len(replayed_call_text(call)) for call in message.tool_calls)
        for message in messages
    )


def call_precedes(
    completion: ModelCompletion | None,
    *,
    step_index: StepSeq,
    next_step_index: StepSeq | None,
) -> bool:
    """Whether a turn made a call and the next item is the Step right after it.

    Only that next Step can record what this call produced; its own recorded
    flag then says whether it did (`observation_is_call_result`).
    """

    if completion is None or executed_call(completion) is None:
        return False
    if next_step_index is None:
        return False
    return int(next_step_index) == int(step_index) + 1


def replayed_call_messages(
    completion: ModelCompletion,
    observation: ObservationParts,
) -> tuple[AgentProviderMessage, AgentProviderMessage]:
    """The assistant message carrying the Step's call, then that call's result.

    Only the call the Step ran is replayed; any later call of the same reply
    is not part of the conversation.
    """

    call = executed_call(completion)
    if call is None:
        raise ValueError(
            "replayed_call_messages: a replayed completion carries the call its "
            "Step ran; tool_calls=0"
        )
    return (
        AgentProviderMessage(
            role=AgentProviderRole.ASSISTANT,
            content=completion.content,
            reasoning_continuity=required_reasoning(completion, replay_call=True),
            tool_calls=(call,),
        ),
        AgentProviderMessage(
            role=AgentProviderRole.TOOL,
            content=interleaved_user_content(
                "",
                (),
                observation.segments,
                text=observation.content,
                media=observation.media,
            ),
            tool_call_id=call.call_id,
        ),
    )


__all__ = [
    "MEDIA_CHARS",
    "NO_OBSERVATION",
    "AgentProviderMessage",
    "AgentProviderRole",
    "ObservationParts",
    "append_completion",
    "call_precedes",
    "joined_message_text",
    "replayed_call_messages",
    "replayed_call_text",
    "request_chars",
    "turn_user_content",
]
