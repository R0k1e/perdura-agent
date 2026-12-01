from __future__ import annotations

from perdura.kernel.execution.profile_config import (
    ModelConfig,
    model_streams_completion,
)


def _model(*, stream: bool) -> ModelConfig:
    return ModelConfig(
        model_name="model-x",
        provider="litellm",
        stream=stream,
    )


def test_known_streaming_model_streams() -> None:
    assert (
        model_streams_completion(
            {"model-x": _model(stream=True)},
            model_id="model-x",
            default_model_id="other",
        )
        is True
    )


def test_known_non_streaming_model_does_not_stream() -> None:
    assert (
        model_streams_completion(
            {"model-x": _model(stream=False)},
            model_id="model-x",
            default_model_id="other",
        )
        is False
    )


def test_missing_model_defaults_to_streaming() -> None:
    assert (
        model_streams_completion(
            {},
            model_id=None,
            default_model_id="",
        )
        is True
    )
