"""LLM service registry."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial

from perdura.abi.plugin.ownership import ContributionOwnerChain, IMProfileOwner
from perdura.abi.plugin.provider import (
    ILLMService,
    ProviderInferenceConfig,
    ProviderModelConfig,
    ProviderModelMetadata,
)
from perdura.abi.plugin.security import SecretBindingMetadata, SecretNotBoundError
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.app.config.derive import project_instance_model
from perdura.app.config.secret_io import resolve_optional_env_ref
from perdura.app.plugin_host.deferred_bindings import DeferredLLMService
from perdura.app.plugin_host.provider_registry import (
    ProviderRegistry,
)
from perdura.app.secret_reads import with_secrets
from perdura.infra.runtime.inference.reliability import SingleCallInferenceService
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.infra.telemetry.otel import CompletionCaptureConfig
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.execution.profile_config import ModelConfig, SystemRuntimeConfig
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.primitive.identities import require_model_id
from perdura.primitive.text_redaction import REDACTION_PLACEHOLDER

# The Claude Code OAuth protocol's own provider identifier. Its single
# authority is `CLAUDE_CODE_PROVIDER` in
# `perdura.plugins.builtin.claude_code_provider.service`; this module cannot
# import that constant directly because the import-linter DAG contract
# "Exact DAG: infra imports only approved owners" (pyproject.toml) forbids
# `perdura.infra` from importing `perdura.plugins`, so the exact string value
# is restated here rather than guessed. Keep this literal in sync with that
# constant's value.
_CLAUDE_CODE_PROTOCOL_PROVIDER = "claude-code"


@dataclass(frozen=True)
class _ServiceEntry:
    provider: ILLMService
    service: SingleCallInferenceService


class LLMRegistry:
    """Build and cache one inference service per resolved provider and model."""

    def __init__(
        self,
        config_reader: Callable[[], SystemRuntimeConfig],
        provider_registry: ProviderRegistry,
        secret_values_reader: Callable[[], Mapping[str, str]],
        diagnostic_sink: RuntimeDiagnosticSink | None = None,
        capture: CompletionCaptureConfig | None = None,
    ) -> None:
        self._config_reader = config_reader
        # Keyed by the registration a resolution answered with, not by the model
        # id alone: two scopes may bind different packages under one model id,
        # and keying by the whole chain would hold one entry per Task instead.
        self._services: dict[tuple[str, str], _ServiceEntry] = {}
        self._provider_registry = provider_registry
        self._secret_values_reader = secret_values_reader
        self._diagnostic_sink = diagnostic_sink
        # Passed straight through to every RetryWrappedLLMService this builds.
        # The composition root passes a `BindableLocalTraceCapture` for the
        # live-runtime registry, since the Instance's tracing config resolves
        # after this registry is constructed
        # (perdura.infra.telemetry.otel.BindableLocalTraceCapture); reading it
        # live at each `.get()` means even a service cached before the real
        # value is bound sees it once bound.
        self._capture = capture

    def get(
        self,
        model_name: str | None,
        *,
        chain: ContributionOwnerChain,
    ) -> SingleCallInferenceService:
        """Resolve one configured model's inference service."""
        return self._entry(model_name, chain=chain).service

    async def prepare(
        self,
        model_name: str | None,
        *,
        chain: ContributionOwnerChain,
    ) -> SingleCallInferenceService:
        """Acquire the selected provider before minting its request deadline."""
        entry = await with_secrets(partial(self._entry, model_name, chain=chain))
        if isinstance(entry.provider, DeferredLLMService):
            await entry.provider.prepare()
        return entry.service

    def _entry(
        self,
        model_name: str | None,
        *,
        chain: ContributionOwnerChain,
    ) -> _ServiceEntry:
        config = self._config_reader()
        name = (
            require_model_id(model_name, field_name="llm registry model_name")
            if model_name is not None
            else require_model_id(
                config.default_model_id,
                field_name="runtime.config.default_model_id",
            )
        )
        model_config = config.models.get(name)
        if model_config is None:
            raise ValueError(
                f"LLMRegistry.get: model_id not configured model_id={name!r}"
            )
        provider_name = str(model_config.provider).strip()
        if not provider_name:
            raise ValueError(
                f"LLMRegistry.get: model provider is missing model_id={name!r}"
            )
        registration = self._provider_registry.require_registration(
            provider_name,
            chain=chain,
        )
        cache_key = (registration.owner, name)
        cached = self._services.get(cache_key)
        if cached is not None:
            return cached
        provider_config = project_provider_config(
            config,
            self._secret_values_reader(),
            model_id=name,
        )
        base_service = registration.spec.factory(provider_config, name)
        retry_wrapped_service = RetryWrappedLLMService(
            base_service,
            config.retry,
            diagnostic_sink=self._diagnostic_sink,
            capture=self._capture,
            completion_redaction_replacements=_secret_redaction_replacements(
                self._secret_values_reader()
            ),
        )
        # Scoped to the registration that answered, not to the chain that
        # reached it: the cache says this service depends only on which
        # registration answered, so anything the service captures must depend
        # only on that too, or a second Task sharing the entry would read a
        # scope it does not belong to.
        registration_scope: ContributionOwnerChain = (registration.scope,)
        service = SingleCallInferenceService(
            config,
            model_name=name,
            llm_service=retry_wrapped_service,
            provider_capability_resolver=lambda provider: (
                self._provider_registry.resolve_capability(
                    provider,
                    chain=registration_scope,
                )
            ),
        )
        entry = _ServiceEntry(base_service, service)
        self._services[cache_key] = entry
        return entry

    def invalidate(self) -> None:
        self._services.clear()


def _secret_redaction_replacements(
    secret_values: Mapping[str, str],
) -> tuple[tuple[str, str], ...]:
    """Redact every currently-configured secret value from a captured completion.

    A completion must never carry a secret verbatim into telemetry.
    `LLMRegistry` has the full resolved secret map (`secret_values_reader`) in
    scope for every model it can build a service for, so this folds over every
    non-empty value in that map.
    """
    return tuple(
        (value, REDACTION_PLACEHOLDER) for value in secret_values.values() if value
    )


def project_provider_model_metadata(model: ModelConfig) -> ProviderModelMetadata:
    """Project provider behavior without consulting a credential backend."""

    return ProviderModelMetadata(
        model_name=model.model_name,
        provider=model.provider,
        api_base=model.api_base,
        args={str(key): value for key, value in model.args.items()},
        stream=model.stream,
        reasoning_effort=(
            model.reasoning_effort.value if model.reasoning_effort is not None else None
        ),
        supports_image_input=model.supports_image_input,
        supports_pdf_input=model.supports_pdf_input,
        supports_audio_input=model.supports_audio_input,
        supports_video_input=model.supports_video_input,
        input_price_per_1m=model.input_price_per_1m,
        output_price_per_1m=model.output_price_per_1m,
        cached_input_price_per_1m=model.cached_input_price_per_1m,
        # The Claude Code route's live cache-marker proof is recorded
        # (PROMPT-TAIL-001): three real
        # sequential requests through the configured subscription proved
        # a cache write on request 1 and cache reads on requests 2 and 3,
        # the second reaching the first's routing prefix and the third
        # reaching the second's retained-tail boundary. Every other
        # route -- including LiteLLM's separate `anthropic` provider --
        # stays unproven and gets no marker.
        anthropic_cache_markers_proven=(
            model.provider == _CLAUDE_CODE_PROTOCOL_PROVIDER
        ),
    )


def selected_provider_model_metadata(
    settings: InstanceSettingsState, model_id: str
) -> SelectedProviderModelMetadata | None:
    """Read one actual Instance model and its declared opaque binding only."""

    model = next((item for item in settings.models if item.model_id == model_id), None)
    if model is None:
        return None
    owner = IMProfileOwner.instance()
    credential = None
    if model.api_key_ref is not None:
        binding = next(
            (
                item
                for item in settings.secret_bindings
                if item.name == model.api_key_ref
            ),
            None,
        )
        if binding is None:
            raise SecretNotBoundError("The selected model credential is not bound")
        credential = SecretBindingMetadata(
            name=binding.name,
            owner=owner,
            binding_identity=binding.binding_identity,
        )
    return SelectedProviderModelMetadata(
        model_id=model.model_id,
        definition_message_id=model.definition_message_id,
        owner=owner,
        configuration=project_provider_model_metadata(project_instance_model(model)),
        api_key_binding=credential,
    )


def project_provider_config(
    config: SystemRuntimeConfig,
    secret_values: Mapping[str, str],
    *,
    model_id: str | None = None,
) -> ProviderInferenceConfig:
    """Expose only primitive, provider-required runtime configuration."""

    models = {
        model_id: ProviderModelConfig(
            **project_provider_model_metadata(model).model_dump(mode="python"),
            api_key=resolve_optional_env_ref(model.api_key, secret_values),
        )
        for model_id, model in config.models.items()
    }
    name = model_id or config.default_model_id
    selected = config.models[name]
    limit = selected.reply_limit(config.runtime.execution.max_output_tokens)
    if "max_tokens" in selected.args:
        models[name] = models[name].model_copy(
            update={"args": {**selected.args, "max_tokens": limit}}
        )
    return ProviderInferenceConfig(
        default_model_id=config.default_model_id,
        seed=config.seed,
        models=models,
        max_output_tokens=limit,
    )
