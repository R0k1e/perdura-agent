"""Inspect the actual LiteLLM HTTP body, beyond the adapter kwargs boundary."""

import json

import httpx
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from perdura.abi.plugin.output_cap import (
    DEFAULT_REPLY_OUTPUT_TOKENS,
    default_reply_output_tokens,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.sdk import bind
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.primitive.identities import SecretName
from perdura.primitive.secrets import EnvRef

pytestmark = pytest.mark.contract_family("runtime.sandbox")

litellm = bind("litellm")

# A model the bundled table describes: its default follows the table's own
# stated maximum, read from the table so a table update cannot stale the test.
_DESCRIBED_ANTHROPIC_MODEL = "claude-haiku-4-5"


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("operator_cap", [None, 32768])
async def test_unknown_chat_model_carries_the_default_reply_cap_on_the_wire(
    stream: bool, operator_cap: int | None
) -> None:
    with QueuedInferenceServer(
        (execute_python_turn("Return the answer.", "return 42"),)
    ) as peer:
        model_id = "unknown-model"
        args = {} if operator_cap is None else {"max_tokens": operator_cap}
        config = ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id=model_id,
            models={
                model_id: ModelConfig(
                    model_name="model-not-in-litellm-table",
                    provider="openai",
                    stream=stream,
                    api_base=f"http://127.0.0.1:{peer.port}/{'v1' if stream else 'unstreamed/v1'}",
                    api_key=EnvRef(env_name=SecretName("LOCAL_TEST_KEY")),
                    args=args,
                )
            },
        )
        service = LiteLLMService(
            project_provider_config(config, {"LOCAL_TEST_KEY": "local-test-key"}),
            model_id,
        )
        completion = (
            await service.complete(
                [{"role": "user", "content": "return the answer"}],
                deadline=create_local_deadline(30.0),
                stream_idle_timeout_seconds=5.0,
                model_name=model_id,
                request_kwargs={
                    "tools": [
                        {
                            "type": "function",
                            "name": "execute_python",
                            "description": "Run Python code.",
                            "parameters": {
                                "type": "object",
                                "properties": {"code": {"type": "string"}},
                                "required": ["code"],
                            },
                        }
                    ]
                },
            )
        ).unwrap()
        assert completion.tool_calls[0].arguments == {"code": "return 42"}
        assert peer.request_count == 1
        sent = peer.received_payloads[0]
        if operator_cap is None:
            assert sent.get("max_tokens", sent.get("max_completion_tokens")) == 32000
        else:
            assert (
                sent.get("max_tokens", sent.get("max_completion_tokens"))
                == operator_cap
            )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_name,operator_cap",
    [
        ("claude-not-in-litellm-table", 32768),
        ("claude-not-in-litellm-table", None),
        (_DESCRIBED_ANTHROPIC_MODEL, None),
        (_DESCRIBED_ANTHROPIC_MODEL, 8192),
    ],
)
async def test_anthropic_output_budget_preserves_operator_cap(
    monkeypatch: pytest.MonkeyPatch,
    operator_cap: int | None,
    model_name: str,
) -> None:
    entry = litellm.model_cost.get(model_name)
    expected_default = default_reply_output_tokens(
        DEFAULT_REPLY_OUTPUT_TOKENS, entry["max_output_tokens"] if entry else None
    )
    sent: list[dict[str, object]] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            request=request,
            json={
                "id": "msg-budget",
                "type": "message",
                "role": "assistant",
                "model": model_name,
                "content": [{"type": "text", "text": "answer"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    model_id = "unknown-anthropic"
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=model_id,
        models={
            model_id: ModelConfig(
                model_name=model_name,
                provider="anthropic",
                stream=False,
                api_base="http://127.0.0.1:1",
                api_key=EnvRef(env_name=SecretName("LOCAL_TEST_KEY")),
                args={} if operator_cap is None else {"max_tokens": operator_cap},
            )
        },
    )
    service = LiteLLMService(
        project_provider_config(config, {"LOCAL_TEST_KEY": "local-test-key"}), model_id
    )
    completion = (
        await service.complete(
            [{"role": "user", "content": "answer"}],
            deadline=create_local_deadline(30.0),
            stream_idle_timeout_seconds=5.0,
            model_name=model_id,
        )
    ).unwrap()
    assert completion.content == "answer"
    assert len(sent) == 1
    assert sent[0]["max_tokens"] == (
        expected_default if operator_cap is None else operator_cap
    )
