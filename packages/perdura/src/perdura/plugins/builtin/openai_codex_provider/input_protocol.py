"""Project the Agent's messages into Codex Responses instructions and input."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.plugin.provider import LLMMessage
from perdura.plugins.builtin.openai_codex_provider.media_inputs import (
    codex_responses_parts_from_media_ref,
)
from perdura.plugins.provider_responses import project_responses_input


def _says_nothing(message: LLMMessage) -> bool:
    """Whether this turn is whitespace alone; a call's result always counts."""
    content = message.get("content")
    return (
        message.get("role") in {"user", "assistant"}
        and isinstance(content, str)
        and not content.strip()
    )


def codex_request_input(
    messages: Sequence[LLMMessage], *, model: str = ""
) -> tuple[str, list[dict[str, object]]]:
    """The ``instructions`` and ``input`` of one Codex request.

    A message of only whitespace says nothing, so just its calls are sent.
    """
    return project_responses_input(
        [
            {**message, "content": ""} if _says_nothing(message) else message
            for message in messages
        ],
        media_renderer=lambda block: list(
            codex_responses_parts_from_media_ref(block, model=model)
        ),
        plain_user_text=True,
    )


__all__ = ["codex_request_input"]
