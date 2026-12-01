from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum
from math import isfinite
from typing import Protocol

from anyio.to_thread import run_sync
from perdura.abi.plugin.provider import (
    ProviderAuthStatus,
    ProviderLoginStatus,
    ProviderModelPrice,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    MutationCallContext,
    ValidationBoundaryError,
    boundary_result,
)
from perdura.app.config.scoped_settings import (
    ScopedModelsSettingsPatch,
    ScopedSettingsPatch,
)
from perdura.app.provider_configuration import (
    ProviderConfigurationDescriptor,
    ProviderListResult,
    ProviderSetRequest,
    ProviderSetResult,
)
from perdura.app.settings_use_cases import InstanceSettingsRuntime
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelEntryView,
    ModelSettingsView,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ModelId
from returns.result import Failure, Result, Success

_LOCAL_SUBSCRIPTION_CREDENTIAL_MODE = "local_subscription"
_LOGGED_IN_STATUS = "logged_in"


class ProviderDescriptorSource(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def auth_mode(self) -> StrEnum: ...

    @property
    def default_api_base_url(self) -> str | None: ...

    @property
    def auth_label(self) -> str: ...

    @property
    def auth_copy(self) -> str: ...

    @property
    def requires_api_key(self) -> bool: ...

    @property
    def accepts_auth_file(self) -> bool: ...

    @property
    def account_usage_access_mode(self) -> StrEnum: ...

    @property
    def auth_file_path(self) -> str | None: ...

    @property
    def login_status(self) -> StrEnum: ...


class ProviderCapabilitySource(Protocol):
    @property
    def credential_mode(self) -> StrEnum: ...

    @property
    def requires_api_key(self) -> bool | None: ...

    @property
    def login_hint(self) -> str: ...

    @property
    def supports_custom_base_url(self) -> bool: ...

    @property
    def supports_non_streaming(self) -> bool: ...

    @property
    def auth_status_provider(self) -> Callable[[], ProviderAuthStatus] | None: ...

    def resolve_default_base_url(self) -> str | None: ...


def provider_accepts_api_base(
    api_base: str,
    capability: ProviderCapabilitySource,
) -> bool:
    configured_base = api_base.strip()
    return (
        not configured_base
        or capability.supports_custom_base_url
        or configured_base == capability.resolve_default_base_url()
    )


class ProviderRegistrySource(Protocol):
    def list_provider_descriptors(self) -> tuple[ProviderDescriptorSource, ...]: ...

    def resolve_provider_capability(
        self,
        provider_name: str,
    ) -> ProviderCapabilitySource | None: ...


class ProviderSettings(Protocol):
    def read_instance_models(
        self,
        runtime: InstanceSettingsRuntime,
    ) -> ModelSettingsView: ...

    async def patch_instance(
        self,
        runtime: InstanceSettingsRuntime,
        patch: ScopedSettingsPatch,
        idempotency_key: IdempotencyKey,
    ) -> None: ...


class ProviderConfigurationPort(Protocol):
    def list_configuration(
        self,
        context: BoundaryCallContext,
    ) -> Result[ProviderListResult, BoundaryError]: ...

    async def set_provider(
        self,
        context: MutationCallContext,
        request: ProviderSetRequest,
    ) -> Result[ProviderSetResult, BoundaryError]: ...


class ModelPriceReader(Protocol):
    """The bundled price table's price for one provider model, or None."""

    def __call__(
        self, provider: str, model_name: str
    ) -> Awaitable[ProviderModelPrice | None]: ...


class ProviderConfigurationService:
    def __init__(
        self,
        *,
        registry: ProviderRegistrySource,
        settings: ProviderSettings,
        runtime: InstanceSettingsRuntime,
        read_price: ModelPriceReader,
    ) -> None:
        self._registry = registry
        self._settings = settings
        self._runtime = runtime
        self._read_price = read_price

    def list_configuration(
        self,
        context: BoundaryCallContext,
    ) -> Result[ProviderListResult, BoundaryError]:
        del context
        model_settings = self._settings.read_instance_models(self._runtime)
        return Success(build_provider_list_result(self._registry, model_settings))

    async def set_provider(
        self,
        context: MutationCallContext,
        request: ProviderSetRequest,
    ) -> Result[ProviderSetResult, BoundaryError]:
        current_settings = self._settings.read_instance_models(self._runtime)
        model_id = ModelId(request.model_entry.model_id.strip() or "default")
        current_model = next(
            (model for model in current_settings.models if model.model_id == model_id),
            None,
        )
        effective_model = _effective_model_entry(
            request=request,
            model_id=model_id,
            current_model=current_model,
        )
        provider_name = effective_model.protocol.strip().lower()
        model_name = effective_model.model_name.strip()
        if not provider_name:
            return Failure(
                _validation_error(
                    "ProviderConfigurationService.set_provider: provider is required"
                )
            )
        if not model_name:
            return Failure(
                _validation_error(
                    "ProviderConfigurationService.set_provider: model is required"
                )
            )
        model_validation_error = _model_validation_error(effective_model)
        if model_validation_error is not None:
            return Failure(_validation_error(model_validation_error))
        registry = self._registry
        capability = registry.resolve_provider_capability(provider_name)
        if capability is None:
            available = ", ".join(
                descriptor.name for descriptor in registry.list_provider_descriptors()
            )
            return Failure(
                _validation_error(
                    "ProviderConfigurationService.set_provider: "
                    f"provider={provider_name!r} is not registered; available=[{available}]"
                )
            )
        if (
            _enum_value(capability.credential_mode)
            == _LOCAL_SUBSCRIPTION_CREDENTIAL_MODE
        ):
            probe = capability.auth_status_provider
            auth_status = (
                (await run_sync(probe)).login_status
                if probe is not None
                else ProviderLoginStatus.UNKNOWN
            )
            auth_file = effective_model.args.get("auth_file")
            has_auth_file = isinstance(auth_file, str) and bool(auth_file.strip())
            if _enum_value(auth_status) != _LOGGED_IN_STATUS and not has_auth_file:
                return Failure(
                    _validation_error(
                        _subscription_login_error(provider_name, capability)
                    )
                )
            effective_model = await self._with_estimated_price(
                effective_model, provider_name, model_name
            )
        has_api_key = bool((request.model_entry.api_key or "").strip())
        has_api_key_ref = bool((effective_model.api_key_ref or "").strip())
        if (
            bool(capability.requires_api_key)
            and not has_api_key
            and not has_api_key_ref
        ):
            return Failure(
                _validation_error(
                    "ProviderConfigurationService.set_provider: "
                    f"provider={provider_name!r} requires an API key; pass --api-key-env or --api-key-stdin"
                )
            )
        if not provider_accepts_api_base(effective_model.api_base, capability):
            return Failure(
                _validation_error(
                    "ProviderConfigurationService.set_provider: "
                    f"provider={provider_name!r} does not support a custom "
                    "api_base"
                )
            )
        if effective_model.stream is False and not capability.supports_non_streaming:
            return Failure(
                _validation_error(
                    "ProviderConfigurationService.set_provider: "
                    f"provider={provider_name!r} does not support stream=False"
                )
            )
        normalized_model = effective_model.model_copy(
            update={
                "provider": provider_name,
                "model_name": model_name,
                "api_base": effective_model.api_base.strip(),
            }
        )
        return await boundary_result(
            lambda: self._set_provider(
                context=context,
                request=request,
                current_settings=current_settings,
                effective_model=normalized_model,
                model_id=model_id,
                provider_name=provider_name,
                model_name=model_name,
            )
        )

    async def _with_estimated_price(
        self, model: ModelEntryPatch, provider_name: str, model_name: str
    ) -> ModelEntryPatch:
        """Store the table price as a subscription model's estimate.

        A price already stored is kept, and a model the table does not
        describe stays unpriced.
        """

        if model.input_price_per_1m > 0.0 or model.output_price_per_1m > 0.0:
            return model
        price = await self._read_price(provider_name, model_name)
        if price is None:
            return model
        return model.model_copy(
            update={
                "input_price_per_1m": price.input_per_1m,
                "output_price_per_1m": price.output_per_1m,
            }
        )

    async def _set_provider(
        self,
        *,
        context: MutationCallContext,
        request: ProviderSetRequest,
        current_settings: ModelSettingsView,
        effective_model: ModelEntryPatch,
        model_id: ModelId,
        provider_name: str,
        model_name: str,
    ) -> ProviderSetResult:
        current_default_model_id = current_settings.default_model_id.strip()
        default_model_id = (
            model_id
            if request.make_default is True or not current_default_model_id
            else ModelId(current_default_model_id)
        )
        current_models = {
            model.model_id: ModelEntryPatch(
                model_id=model.model_id,
                model_name=model.model_name,
                protocol=model.protocol,
                api_base=model.api_base,
                api_key_ref=model.api_key_ref or None,
                stream=model.stream,
                context_window=model.context_window,
                input_price_per_1m=model.input_price_per_1m,
                output_price_per_1m=model.output_price_per_1m,
                args=dict(model.args),
                reasoning_effort=model.reasoning_effort,
                supports_image_input=model.supports_image_input,
                supports_pdf_input=model.supports_pdf_input,
                supports_audio_input=model.supports_audio_input,
                supports_video_input=model.supports_video_input,
            )
            for model in current_settings.models
        }
        current_models[model_id] = effective_model
        patch = ScopedSettingsPatch(
            models=ScopedModelsSettingsPatch(
                default_model_id=default_model_id,
                models=tuple(current_models.values()),
            )
        )
        await self._settings.patch_instance(
            self._runtime,
            patch,
            context.idempotency_key,
        )
        return ProviderSetResult(
            protocol=provider_name,
            model=model_name,
            model_id=model_id,
            default_model_id=default_model_id,
            message="Provider configuration saved.",
        )


def _effective_model_entry(
    *,
    request: ProviderSetRequest,
    model_id: ModelId,
    current_model: ModelEntryView | None,
) -> ModelEntryPatch:
    payload: dict[str, object] = (
        {"model_id": model_id}
        if current_model is None
        else current_model.model_dump(mode="python")
    )
    requested_fields = request.model_entry.model_fields_set
    for field_name in (
        "model_name",
        "protocol",
        "api_base",
        "stream",
        "context_window",
        "input_price_per_1m",
        "output_price_per_1m",
        "args",
        "reasoning_effort",
        "supports_image_input",
        "supports_pdf_input",
        "supports_audio_input",
        "supports_video_input",
    ):
        if field_name in requested_fields:
            payload[field_name] = getattr(request.model_entry, field_name)

    previous_provider = (
        "" if current_model is None else current_model.protocol.strip().lower()
    )
    effective_provider = str(payload.get("protocol", "")).strip().lower()
    provider_changed = current_model is not None and (
        effective_provider != previous_provider
    )
    if provider_changed:
        payload["api_key_ref"] = None

    if "api_key" in requested_fields:
        payload["api_key"] = request.model_entry.api_key

    current_args = {} if current_model is None else dict(current_model.args)
    effective_args = (
        dict(request.model_entry.args)
        if "args" in requested_fields
        else current_args.copy()
    )
    if (
        not provider_changed
        and "auth_file" not in request.model_fields_set
        and isinstance(current_args.get("auth_file"), str)
    ):
        effective_args["auth_file"] = current_args["auth_file"]
    if provider_changed and "auth_file" not in request.model_fields_set:
        effective_args.pop("auth_file", None)
    if "auth_file" in request.model_fields_set:
        requested_auth_file = (request.auth_file or "").strip()
        if requested_auth_file:
            effective_args["auth_file"] = requested_auth_file
        if not requested_auth_file:
            effective_args.pop("auth_file", None)
    payload["args"] = effective_args
    return ModelEntryPatch.model_validate(payload)


def _model_validation_error(model: ModelEntryPatch) -> str | None:
    if model.context_window < 0:
        return (
            "ProviderConfigurationService.set_provider: context_window must be "
            f"non-negative; model_id={model.model_id!r} "
            f"context_window={model.context_window!r}"
        )
    for field_name, value in (
        ("input_price_per_1m", model.input_price_per_1m),
        ("output_price_per_1m", model.output_price_per_1m),
    ):
        if value >= 0.0 and isfinite(value):
            continue
        return (
            "ProviderConfigurationService.set_provider: model price must be a "
            f"finite non-negative value; model_id={model.model_id!r} "
            f"field={field_name!r} value={value!r}"
        )
    return None


def _enum_value(value: StrEnum) -> str:
    return value.value


def _provider_descriptor(
    source: ProviderDescriptorSource,
) -> ProviderConfigurationDescriptor:
    return ProviderConfigurationDescriptor(
        name=source.name,
        auth_mode=_enum_value(source.auth_mode),
        default_api_base_url=source.default_api_base_url,
        auth_label=source.auth_label,
        auth_copy=source.auth_copy,
        requires_api_key=source.requires_api_key,
        accepts_auth_file=source.accepts_auth_file,
        account_usage_access_mode=_enum_value(source.account_usage_access_mode),
        auth_file_path=source.auth_file_path,
        login_status=_enum_value(source.login_status),
    )


def _list_provider_configuration_descriptors(
    registry: ProviderRegistrySource,
) -> tuple[ProviderConfigurationDescriptor, ...]:
    return tuple(
        _provider_descriptor(source) for source in registry.list_provider_descriptors()
    )


def build_provider_list_result(
    registry: ProviderRegistrySource,
    model_settings: ModelSettingsView,
) -> ProviderListResult:
    return ProviderListResult(
        providers=_list_provider_configuration_descriptors(registry),
        default_model_id=model_settings.default_model_id,
        models=model_settings.models,
    )


def _subscription_login_error(
    provider_name: str, capability: ProviderCapabilitySource | None
) -> str:
    if capability is not None and capability.login_hint:
        return capability.login_hint
    normalized = provider_name.strip().lower()
    return (
        f"Provider {normalized!r} requires local subscription login; complete the "
        "provider login in a terminal, then retry provider setup."
    )


def _validation_error(message: str) -> ValidationBoundaryError:
    return ValidationBoundaryError(problem=BoundaryProblem(message=message))


__all__ = ["ProviderConfigurationService", "build_provider_list_result"]
