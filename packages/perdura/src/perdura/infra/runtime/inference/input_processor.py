"""Input side models and normalization for single-call inference reliability."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from perdura.abi.plugin.provider import (
    LLMMessage,
    ProviderCapability,
    ProviderCapabilityResolver,
)
from perdura.kernel.execution.profile_config import SystemRuntimeConfig


class ExpectedOutputKind(StrEnum):
    """Expected output contract for one inference call."""

    TEXT = "text"
    CODE = "code"
    JSON = "json"


_CONTROL_ARGS = frozenset({"model_name"})
_RESPONSE_MESSAGE_STATUSES = {"completed", "incomplete", "in_progress"}


@dataclass(frozen=True)
class NormalizedInputProfile:
    """Normalized input-side profile derived from global + model configuration."""

    model_name: str
    api_model_name: str
    provider: str | None
    api_base: str | None

    @classmethod
    def resolve(
        cls, config: SystemRuntimeConfig, model_name: str
    ) -> NormalizedInputProfile:
        model_config = config.models.get(model_name)
        if model_config is None:
            available_models = ", ".join(sorted(config.models))
            raise ValueError(
                "Unknown model for input normalization: "
                f"model_name={model_name!r} available_models=[{available_models}]"
            )

        model_api_base = _non_empty(model_config.api_base)
        return cls(
            model_name=model_name,
            api_model_name=model_config.model_name,
            provider=model_config.provider,
            api_base=model_api_base,
        )


@dataclass(frozen=True)
class InferenceIntent:
    """Call intent after request-side normalization."""

    model_name: str
    messages: tuple[LLMMessage, ...]
    temperature: float
    request_overrides: dict[str, object]
    expected_output_kind: ExpectedOutputKind


@dataclass(frozen=True)
class BuiltInferenceRequest:
    """Executable request materialization used by reliability wrapper."""

    model_name: str
    messages: tuple[LLMMessage, ...]
    temperature: float
    request_kwargs: dict[str, object]
    profile: NormalizedInputProfile
    debug_request_url: str = ""


class InputProcessor:
    """Normalize model-level inputs before execution."""

    def __init__(
        self,
        config: SystemRuntimeConfig,
        model_name: str,
        *,
        provider_capability_resolver: ProviderCapabilityResolver,
    ) -> None:
        self._config = config
        self._model_name = model_name
        self._provider_capability_resolver = provider_capability_resolver

    def build_intent(
        self,
        messages: Sequence[LLMMessage],
        *,
        model_name: str = "",
        temperature: float = 0.0,
        expected_output_kind: ExpectedOutputKind = ExpectedOutputKind.TEXT,
        **kwargs: object,
    ) -> InferenceIntent:
        resolved_model = self._resolve_model_name(model_name)
        _ = NormalizedInputProfile.resolve(self._config, resolved_model)
        request_kwargs = _filter_intent_kwargs(kwargs)
        return InferenceIntent(
            model_name=resolved_model,
            messages=tuple(messages),
            temperature=float(temperature),
            request_overrides=request_kwargs,
            expected_output_kind=expected_output_kind,
        )

    def build_request(
        self,
        messages: Sequence[LLMMessage],
        *,
        model_name: str = "",
        temperature: float = 0.0,
        expected_output_kind: ExpectedOutputKind = ExpectedOutputKind.TEXT,
        **kwargs: object,
    ) -> BuiltInferenceRequest:
        intent = self.build_intent(
            messages,
            model_name=model_name,
            temperature=temperature,
            expected_output_kind=expected_output_kind,
            **kwargs,
        )
        profile = NormalizedInputProfile.resolve(self._config, intent.model_name)
        return BuiltInferenceRequest(
            model_name=intent.model_name,
            messages=intent.messages,
            temperature=intent.temperature,
            request_kwargs=dict(intent.request_overrides),
            profile=profile,
            debug_request_url=_build_debug_request_url(
                profile,
                provider_capability_resolver=self._provider_capability,
            ),
        )

    def _resolve_model_name(self, model_name: str) -> str:
        return model_name or self._model_name

    def _provider_capability(self, provider_name: str) -> ProviderCapability | None:
        return self._provider_capability_resolver(provider_name)


def _filter_intent_kwargs(raw: dict[str, object]) -> dict[str, object]:
    return {str(key): value for key, value in raw.items() if key not in _CONTROL_ARGS}


def _non_empty(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _build_debug_request_url(
    profile: NormalizedInputProfile,
    *,
    provider_capability_resolver: ProviderCapabilityResolver,
) -> str:
    capability = (
        provider_capability_resolver(profile.provider)
        if isinstance(profile.provider, str) and profile.provider.strip()
        else None
    )
    request_path = (
        capability.debug_request_path if capability is not None else "chat/completions"
    )
    base_url = _non_empty(profile.api_base)
    if base_url is None and capability is not None:
        base_url = capability.resolve_default_base_url()
    if base_url:
        return f"{base_url.rstrip('/')}/{request_path}"
    return ""


__all__ = [
    "BuiltInferenceRequest",
    "ExpectedOutputKind",
    "InferenceIntent",
    "InputProcessor",
    "NormalizedInputProfile",
]
