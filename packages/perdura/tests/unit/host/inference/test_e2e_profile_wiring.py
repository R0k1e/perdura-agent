from __future__ import annotations

from types import SimpleNamespace

import pytest
from helpers.config_service import build_test_runtime_config
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import LiteLLMService


def _service_for_provider(
    provider: str,
    *,
    model_name: str = "x-model",
    model_args: dict[str, object] | None = None,
) -> tuple[LiteLLMService, dict[str, object], object]:
    captured: dict[str, object] = {}

    async def _fake_acompletion(**kwargs: object) -> SimpleNamespace:
        captured.update({str(k): v for k, v in kwargs.items()})
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(input_tokens=11, output_tokens=5, total_tokens=16),
        )

    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=model_name,
        models={
            model_name: ModelConfig(
                model_name=model_name,
                provider=provider,
                stream=False,
                args=model_args or {},
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), model_name)
    return service, captured, _fake_acompletion


def _deadline():
    return create_local_deadline(60.0)


@pytest.mark.asyncio
async def test_top_level_override_merges_to_request(monkeypatch) -> None:
    service, captured, fake_acompletion = _service_for_provider(
        "openai",
        model_args={"temperature": 0.1},
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion", fake_acompletion
    )

    await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=_deadline(),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={"top_p": 0.9},
    )

    assert captured["top_p"] == 0.9


@pytest.mark.asyncio
async def test_gpt5_request_payload_uses_developer_role(monkeypatch) -> None:
    service, captured, fake_acompletion = _service_for_provider(
        "openai",
        model_name="gpt-5.4",
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion", fake_acompletion
    )

    await service.complete(
        [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "hello"},
        ],
        deadline=_deadline(),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
    )

    messages = captured["messages"]
    assert isinstance(messages, list)
    assert messages[0]["role"] == "developer"
    assert messages[1]["role"] == "user"


@pytest.mark.asyncio
async def test_extra_body_override_merges_into_final_request(monkeypatch) -> None:
    service, captured, fake_acompletion = _service_for_provider("openai")
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion", fake_acompletion
    )

    await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=_deadline(),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={"extra_body": {"custom": True}},
    )

    extra_body = captured["extra_body"]
    assert extra_body["custom"] is True
