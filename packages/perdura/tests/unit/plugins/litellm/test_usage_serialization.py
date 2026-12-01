"""Chat Completions usage must not serialize as ResponseAPIUsage."""

from __future__ import annotations

import json
import warnings
from unittest.mock import AsyncMock

from perdura.abi.plugin.provider import (
    CostBasis,
    ProviderInferenceConfig,
    ProviderModelConfig,
    UsageMetrics,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.response_shape import bounded_json_snapshot
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.litellm.service import LiteLLMService

ResponsesAPIResponse = _litellm_bind(
    "litellm.types.llms.openai", "ResponsesAPIResponse"
)

_CHAT_COMPLETIONS_USAGE = {
    "prompt_tokens": 18,
    "completion_tokens": 7,
    "total_tokens": 25,
    "video_tokens": None,
    "prompt_tokens_details": {"cached_tokens": 4},
}


def _response_with_chat_completions_usage() -> ResponsesAPIResponse:
    response = ResponsesAPIResponse.model_validate(
        {
            "id": "resp_test",
            "created_at": 1,
            "output": [
                {
                    "type": "message",
                    "id": "msg_test",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
            "usage": {
                "input_tokens": 18,
                "output_tokens": 7,
                "total_tokens": 25,
            },
        }
    )
    object.__setattr__(response, "usage", dict(_CHAT_COMPLETIONS_USAGE))
    return response


def _response_api_usage_warnings(
    caught: tuple[warnings.WarningMessage, ...],
) -> tuple[str, ...]:
    """Warnings that mean Chat Completions usage was dumped as ResponseAPIUsage."""
    return tuple(
        str(item.message)
        for item in caught
        if "PydanticSerializationUnexpectedValue" in str(item.message)
        and "ResponseAPIUsage" in str(item.message)
    )


async def test_chat_completions_usage_dict_snapshots_without_response_api_usage_warning(
    monkeypatch,
) -> None:
    """A Chat Completions usage dict with extra keys such as video_tokens must
    snapshot without PydanticSerializationUnexpectedValue, and still
    yield the same token integers through the public completion boundary.
    """
    response = _response_with_chat_completions_usage()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        snapshot = bounded_json_snapshot(response)
        dumped = response.model_dump(mode="json", exclude={"usage"})

    assert _response_api_usage_warnings(tuple(caught)) == ()
    snapshot_payload = json.loads(snapshot)
    assert snapshot_payload["usage"]["prompt_tokens"] == 18
    assert snapshot_payload["usage"]["completion_tokens"] == 7
    assert snapshot_payload["usage"]["total_tokens"] == 25
    assert snapshot_payload["usage"]["video_tokens"] is None
    assert snapshot_payload["usage"]["prompt_tokens_details"]["cached_tokens"] == 4
    assert "usage" not in dumped

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        AsyncMock(return_value=response),
    )
    service = LiteLLMService(
        ProviderInferenceConfig(
            default_model_id="recorded",
            seed=0,
            models={
                "recorded": ProviderModelConfig(
                    model_name="gpt-test", provider="responses", stream=False
                )
            },
        ),
        "recorded",
    )
    result = await service.complete(
        [],
        deadline=create_local_deadline(30),
        stream_idle_timeout_seconds=30,
        model_name="recorded",
    )
    completion = result.unwrap()
    assert completion.content == ""
    assert completion.usage == UsageMetrics(
        input_tokens=18,
        cached_input_tokens=4,
        output_tokens=7,
        total_tokens=25,
        total_cost=0.0,
        cost_basis=CostBasis.NONE,
    )
