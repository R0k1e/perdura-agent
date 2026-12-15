"""Anthropic cache breakpoints across consecutive tool-loop Steps.

Only the latest assistant call replays its signed thinking, so an entry
written after it hashes thinking the next Step strips. The marker on the last
block before that assistant writes an entry the next Step reaches unchanged.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from perdura.abi.plugin.provider import (
    AnthropicCacheBoundaryKind,
    LLMMessage,
    ModelReasoningContinuity,
    PromptCacheBoundary,
    PromptCacheDirective,
    ProviderInferenceConfig,
    ProviderModelConfig,
    apply_anthropic_prompt_cache_directive,
    fingerprint_prompt_cache_prefix,
    fingerprint_prompt_cache_retained_tail,
    prompt_cache_leading_text,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
)

MODEL = "claude-opus-5-5"
SYSTEM = "stable system instructions"
ROUTING_PREFIX = "[Me]\nresident definition"
FIRST_USER = ROUTING_PREFIX + "\n\n[Code History]\nhistory body\n\n[Task]\ngoal"
ALL_KINDS = frozenset(AnthropicCacheBoundaryKind)
EPHEMERAL = {"type": "ephemeral"}


def _assistant(step: int, *, thinking: bool) -> LLMMessage:
    message: LLMMessage = {
        "role": "assistant",
        "content": f"Calling the tool for step {step}.",
        "tool_calls": [
            {
                "id": f"toolu_{step}",
                "type": "function",
                "function": {"name": "execute_python", "arguments": '{"code":"1"}'},
            }
        ],
    }
    if thinking:
        message["reasoning_continuity"] = ModelReasoningContinuity(
            model_id=MODEL,
            items=[
                {
                    "type": "thinking",
                    "thinking": f"reasoning for step {step}",
                    "signature": f"signature-{step}",
                }
            ],
        )
    return message


def _history(steps: int, *, thinking: bool = True) -> list[LLMMessage]:
    """The Provider messages of the request that runs Step `steps`.

    Each completed Step appends its assistant call, the tool result and the
    next Step's user text, as a Perdura tool loop does.
    """

    messages: list[LLMMessage] = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": FIRST_USER},
    ]
    for step in range(1, steps + 1):
        messages.append(_assistant(step, thinking=thinking))
        messages.append(
            {"role": "tool", "tool_call_id": f"toolu_{step}", "content": f"{step}"}
        )
        messages.append({"role": "user", "content": f"[State Changes]\nstep {step}"})
    return messages


def _directive(
    messages: list[LLMMessage],
    *,
    extended: bool = False,
    routing_one_hour: bool = False,
) -> PromptCacheDirective:
    """Routing, optional extended, and a retained tail on the last tool result."""

    tail_index = max(
        index for index, message in enumerate(messages) if message["role"] == "tool"
    )
    preceding: list[tuple[str, str]] = []
    for message in messages[1 : tail_index + 1]:
        text = prompt_cache_leading_text(message["content"])
        assert text is not None
        preceding.append((message["role"], text))
    tail_text = prompt_cache_leading_text(messages[tail_index]["content"])
    assert tail_text is not None
    return PromptCacheDirective(
        message_index=1,
        content_characters=len(ROUTING_PREFIX),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content=SYSTEM,
            first_user_prefix=ROUTING_PREFIX,
        ),
        extended=(
            PromptCacheBoundary(
                message_index=1,
                content_characters=len(FIRST_USER),
                fingerprint=fingerprint_prompt_cache_prefix(
                    system_role="system",
                    system_content=SYSTEM,
                    first_user_prefix=FIRST_USER,
                ),
            )
            if extended
            else None
        ),
        retained_tail=PromptCacheBoundary(
            message_index=tail_index,
            content_characters=len(tail_text),
            fingerprint=fingerprint_prompt_cache_retained_tail(
                system_role="system",
                system_content=SYSTEM,
                messages_through_boundary=tuple(preceding),
            ),
        ),
    )


class _RecordingClient:
    """Records the request body and answers with one empty completion."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, timeout
        self.payloads.append(payload)
        events: list[dict[str, object]] = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            },
        ]
        for event in events:
            yield event


class _FixedToken:
    def resolve_access_token(self, model_config: object) -> str:
        del model_config
        return "test-token"


def _payload(
    messages: list[LLMMessage],
    *,
    extended: bool = False,
    routing_one_hour: bool = False,
) -> dict[str, object]:
    """The wire body the Claude Code route sends for these messages."""

    client = _RecordingClient()
    service = ClaudeCodeSubscriptionService(
        ProviderInferenceConfig(
            default_model_id="route",
            seed=0,
            models={
                "route": ProviderModelConfig(
                    model_name=MODEL,
                    provider=CLAUDE_CODE_PROVIDER,
                    anthropic_cache_markers_proven=True,
                    args={"routing_cache_ttl": "1h"} if routing_one_hour else {},
                )
            },
        ),
        "route",
        token_provider=_FixedToken(),
        http_client=client,
    )

    async def send() -> None:
        await service.complete(
            messages,
            deadline=create_local_deadline(60.0),
            stream_idle_timeout_seconds=60.0,
            model_name="route",
            request_kwargs={
                "prompt_cache_directive": _directive(messages, extended=extended)
            },
        )

    asyncio.run(send())
    return client.payloads[0]


def _wire_blocks(payload: dict[str, object]) -> list[tuple[str, dict[str, object]]]:
    """Every message block in order, a string content read as one text block."""

    blocks: list[tuple[str, dict[str, object]]] = []
    messages = payload["messages"]
    assert isinstance(messages, list)
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        blocks.extend((message["role"], block) for block in content)
    return blocks


def _has_marker(block: dict[str, object]) -> bool:
    """A marker on the block or, for a tool result, on its own content."""

    nested = block.get("content")
    return "cache_control" in block or (
        isinstance(nested, list)
        and any(isinstance(item, dict) and "cache_control" in item for item in nested)
    )


def _marker_positions(payload: dict[str, object]) -> list[int]:
    return [
        position
        for position, (_role, block) in enumerate(_wire_blocks(payload))
        if _has_marker(block)
    ]


def _without_markers(
    blocks: list[tuple[str, dict[str, object]]],
) -> list[tuple[str, object]]:
    def strip(block: object) -> object:
        if not isinstance(block, dict):
            return block
        stripped = {
            key: value for key, value in block.items() if key != "cache_control"
        }
        nested = stripped.get("content")
        if isinstance(nested, list):
            stripped["content"] = [strip(item) for item in nested]
        return stripped

    return [(role, strip(block)) for role, block in blocks]


def _latest_assistant_position(payload: dict[str, object]) -> int:
    blocks = _wire_blocks(payload)
    return next(
        position
        for position in range(len(blocks) - 1, -1, -1)
        if blocks[position][0] == "assistant"
        and (position == 0 or blocks[position - 1][0] != "assistant")
    )


def test_a_tool_loop_step_marks_the_block_before_the_latest_assistant() -> None:
    payload = _payload(_history(3))
    blocks = _wire_blocks(payload)
    latest = _latest_assistant_position(payload)

    assert blocks[latest][1]["type"] == "thinking"
    # Routing, the block before the latest assistant, and the retained tail.
    assert _marker_positions(payload) == [0, latest - 1, latest + 3]
    assert blocks[latest - 1] == (
        "user",
        {"type": "text", "text": "[State Changes]\nstep 2", "cache_control": EPHEMERAL},
    )
    assert blocks[latest + 3][1]["type"] == "tool_result"


def test_a_round_start_step_keeps_all_four_markers() -> None:
    payload = _payload(_history(3), extended=True)
    latest = _latest_assistant_position(payload)

    assert _marker_positions(payload) == [0, 1, latest - 1, latest + 3]


def test_a_latest_assistant_without_thinking_is_still_preceded_by_a_marker() -> None:
    payload = _payload(_history(3, thinking=False))
    blocks = _wire_blocks(payload)
    latest = _latest_assistant_position(payload)

    assert blocks[latest][1]["type"] == "text"
    assert _marker_positions(payload) == [0, latest - 1, latest + 2]


def test_the_first_tool_step_marks_the_end_of_the_first_user_message_once() -> None:
    """The latest assistant follows the first user message. Its end carries
    the positional marker, or the extended marker when that ends there."""

    assert _marker_positions(_payload(_history(1))) == [0, 1, 5]
    assert _marker_positions(_payload(_history(1), extended=True)) == [0, 1, 5]


def test_a_full_budget_drops_the_marker_before_the_latest_assistant_first() -> None:
    messages = _history(3)
    # One marker already present on an earlier tool result uses the budget the
    # positional marker would need; every directive boundary is kept.
    messages[3] = {**messages[3], "cache_control": EPHEMERAL}
    directive = _directive(messages, extended=True)
    directive_only = frozenset(
        ALL_KINDS - {AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT}
    )

    assert apply_anthropic_prompt_cache_directive(
        messages, directive, realize=ALL_KINDS
    ) == apply_anthropic_prompt_cache_directive(
        messages, directive, realize=directive_only
    )
    assert len(_marker_positions(_payload(messages, extended=True))) == 4


def test_a_one_hour_marker_after_the_target_suppresses_it() -> None:
    messages = _history(3)
    last_tool = len(messages) - 2
    messages[last_tool] = {
        **messages[last_tool],
        "cache_control": {"type": "ephemeral", "ttl": "1h"},
    }

    marked = apply_anthropic_prompt_cache_directive(
        messages,
        _directive(_history(3)),
        realize=frozenset({AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT}),
    )

    assert marked == tuple(messages)


def test_an_opted_in_claude_route_marks_only_its_routing_prefix_for_an_hour() -> None:
    for history_size in (1, 3):
        messages = _history(history_size)
        baseline = _payload(messages, extended=True)
        long_route = _payload(messages, extended=True, routing_one_hour=True)
        positions = _marker_positions(baseline)
        assert _marker_positions(long_route) == positions
        blocks = _wire_blocks(long_route)
        assert blocks[positions[0]][1]["cache_control"] == {
            "type": "ephemeral",
            "ttl": "1h",
        }
        assert all(
            blocks[position][1]["cache_control"] == EPHEMERAL
            for position in positions[1:]
        )


def test_an_existing_short_marker_before_routing_keeps_routing_short() -> None:
    messages = _history(3)
    directive = _directive(messages, extended=True)
    messages[0] = {**messages[0], "cache_control": EPHEMERAL}
    marked = apply_anthropic_prompt_cache_directive(
        messages, directive, realize=ALL_KINDS, routing_one_hour=True
    )
    assert marked == apply_anthropic_prompt_cache_directive(
        messages, directive, realize=ALL_KINDS
    )


def test_no_step_exceeds_anthropics_marker_limit() -> None:
    for steps in range(1, 7):
        for thinking in (True, False):
            for extended in (True, False):
                payload = _payload(
                    _history(steps, thinking=thinking), extended=extended
                )
                assert len(_marker_positions(payload)) <= 4


def test_the_entry_written_before_the_latest_assistant_is_reached_next_step() -> None:
    """Step N's new marker ends a prefix that Step N+1 sends byte for byte,
    while Step N's retained tail does not survive the thinking strip."""

    for steps in range(1, 6):
        current = _payload(_history(steps))
        following = _payload(_history(steps + 1))
        latest = _latest_assistant_position(current)
        written = latest - 1
        assert written in _marker_positions(current)

        current_blocks = _without_markers(_wire_blocks(current))
        following_blocks = _without_markers(_wire_blocks(following))
        assert current["system"] == following["system"]
        assert (
            json.dumps(current_blocks[: written + 1]).encode()
            == json.dumps(following_blocks[: written + 1]).encode()
        )
        # The latest assistant's thinking is gone one Step later.
        assert _wire_blocks(current)[latest][1]["type"] == "thinking"
        assert _wire_blocks(following)[latest][1]["type"] != "thinking"
