from __future__ import annotations

from collections.abc import Callable, Iterable
from time import time

import httpx
from anyio import CancelScope, to_thread
from perdura.abi.observability import InterruptedCallReason
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.abi.plugin.provider import (
    ILLMService,
    MessageRole,
    ModelCompletion,
    ProviderCapability,
    ProviderError,
    ProviderErrorCode,
    WireProtocol,
)
from perdura.abi.plugin.provider_stream_liveness import ProviderStreamWait
from perdura.abi.plugin.upstream_error import (
    UPSTREAM_ERROR_KEY,
    UpstreamErrorText,
    masked_text,
)
from perdura.app.code_tool_contract import code_tool_request_kwargs
from perdura.app.config.derive import project_model_entry
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.provider_configuration_service import provider_accepts_api_base
from perdura.app.secret_reads import with_secrets
from perdura.contracts.config.models import ModelEntryPatch, ModelSettingsView
from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.contracts.dashboard.setup import (
    ProviderTestRefusal,
    ProviderTestRequest,
    ProviderTestResponse,
)
from perdura.infra.runtime.config.model_price import with_listed_price
from perdura.infra.runtime.inference.registry import (
    LLMRegistry,
    project_provider_model_metadata,
)
from perdura.infra.setup.constants import (
    MODEL_API_KEY,
    SETUP_PROVIDER_TEST_BACKSTOP_SECONDS,
    SETUP_PROVIDER_TEST_INSTRUCTIONS,
    SETUP_PROVIDER_TEST_MAX_OUTPUT_TOKENS,
)
from perdura.infra.telemetry.usage_file import OutsideCalls
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.execution.usage import ModelCall, price_recorded_usage
from perdura.kernel.operation.deadline import create_local_deadline
from returns.result import Result, Success


class ProviderSmokeTester:
    def __init__(
        self,
        *,
        plugin_registry: PluginRegistry,
        inference_config_reader: Callable[[], ExperimentConfig],
        read_secret_values: Callable[[], dict[str, str]],
        record_calls: Callable[[OutsideCalls], None],
    ) -> None:
        self._plugin_registry = plugin_registry
        self._inference_config_reader = inference_config_reader
        self._read_secret_values = read_secret_values
        self._record_calls = record_calls

    async def test_provider(self, request: ProviderTestRequest) -> ProviderTestResponse:
        model_entry = request.model_entry
        if not model_entry.protocol.strip():
            return ProviderTestResponse(
                ok=False,
                protocol=model_entry.protocol,
                model=model_entry.model_name,
                message="Provider is required.",
                refusal=ProviderTestRefusal.PROVIDER_REQUIRED,
            )
        if not model_entry.model_name.strip():
            return ProviderTestResponse(
                ok=False,
                protocol=model_entry.protocol,
                model=model_entry.model_name,
                message="Model is required.",
                refusal=ProviderTestRefusal.MODEL_REQUIRED,
            )
        provider_capability = _provider_capability(
            self._plugin_registry,
            model_entry.protocol,
        )
        provider_auth_mode = provider_capability.credential_mode
        requested_auth_mode = request.auth_mode
        if (
            requested_auth_mode is not None
            and requested_auth_mode.value != provider_auth_mode.value
        ):
            return ProviderTestResponse(
                ok=False,
                protocol=model_entry.protocol,
                model=model_entry.model_name,
                message=(
                    f"Protocol {model_entry.protocol} only supports auth mode "
                    f"{provider_auth_mode.value}."
                ),
                refusal=ProviderTestRefusal.AUTH_MODE_UNSUPPORTED,
                credential_mode=provider_auth_mode,
            )
        if not provider_accepts_api_base(model_entry.api_base, provider_capability):
            return ProviderTestResponse(
                ok=False,
                protocol=model_entry.protocol,
                model=model_entry.model_name,
                message=f"Protocol {model_entry.protocol} does not support a custom api_base.",
                refusal=ProviderTestRefusal.API_BASE_UNSUPPORTED,
                credential_mode=provider_auth_mode,
            )
        api_key = model_entry.api_key
        if provider_capability.requires_api_key and not api_key:
            stored = await with_secrets(self._read_secret_values)
            if model_entry.api_key_ref:
                api_key = stored.get(model_entry.api_key_ref)
            if not api_key:
                api_key = stored.get(MODEL_API_KEY)
        if provider_capability.requires_api_key and not api_key:
            return ProviderTestResponse(
                ok=False,
                protocol=model_entry.protocol,
                model=model_entry.model_name,
                message="API key is required for this provider.",
                refusal=ProviderTestRefusal.API_KEY_REQUIRED,
                credential_mode=provider_auth_mode,
            )
        return await self._run_provider_smoke_test(
            request,
            api_key,
            provider_capability=provider_capability,
        )

    async def test_saved_default_model(
        self,
        settings: ModelSettingsView,
        *,
        temperature: float,
        secret_values: dict[str, str],
    ) -> ProviderTestResponse:
        """Run the ordinary provider factory against the saved default entry."""
        entry = next(
            (
                model
                for model in settings.models
                if str(model.model_id) == str(settings.default_model_id)
            ),
            None,
        )
        if entry is None:
            return ProviderTestResponse(
                ok=False,
                protocol="",
                model=str(settings.default_model_id),
                message="Choose and save a default model before completing setup.",
                refusal=ProviderTestRefusal.DEFAULT_MODEL_MISSING,
            )
        protocol = entry.protocol.strip()
        model_id = str(entry.model_id)
        if not protocol or not model_id:
            return ProviderTestResponse(
                ok=False,
                protocol=protocol,
                model=model_id,
                message="The saved default model is incomplete.",
                refusal=ProviderTestRefusal.DEFAULT_MODEL_INCOMPLETE,
            )
        capability = _provider_capability(self._plugin_registry, protocol)
        if not provider_accepts_api_base(entry.api_base, capability):
            return ProviderTestResponse(
                ok=False,
                protocol=protocol,
                model=model_id,
                message=f"Protocol {protocol} does not support a custom API base.",
                refusal=ProviderTestRefusal.API_BASE_UNSUPPORTED,
                credential_mode=capability.credential_mode,
            )
        api_key_ref = entry.api_key_ref.strip()
        api_key = secret_values.get(api_key_ref) if api_key_ref else None
        if capability.requires_api_key and not api_key:
            return ProviderTestResponse(
                ok=False,
                protocol=protocol,
                model=model_id,
                message="The saved default model has no usable API key.",
                refusal=ProviderTestRefusal.API_KEY_REQUIRED,
                credential_mode=capability.credential_mode,
            )
        del temperature
        configured = self._inference_config_reader()
        model_config = project_model_entry(
            ModelEntryPatch(
                model_id=entry.model_id,
                model_name=entry.model_name,
                protocol=protocol,
                api_base=entry.api_base,
                api_key_ref=api_key_ref or None,
                stream=entry.stream,
                context_window=entry.context_window,
                input_price_per_1m=entry.input_price_per_1m,
                output_price_per_1m=entry.output_price_per_1m,
                args=dict(entry.args),
                reasoning_effort=entry.reasoning_effort,
                supports_image_input=entry.supports_image_input,
                supports_pdf_input=entry.supports_pdf_input,
                supports_audio_input=entry.supports_audio_input,
                supports_video_input=entry.supports_video_input,
            ),
            api_key_ref=api_key_ref or None,
        )
        config = _connection_test_config(configured, model_id, model_config).model_copy(
            update={"default_model_id": model_id}
        )
        try:
            llm_service = await LLMRegistry(
                lambda: config,
                provider_registry=self._plugin_registry.provider_registry,
                secret_values_reader=lambda: secret_values,
            ).prepare(model_id, chain=INSTANCE_CONFIGURATION_CHAIN)
        except ValueError as exc:
            return ProviderTestResponse(
                ok=False,
                protocol=protocol,
                model=model_id,
                message=(
                    "The saved default model could not complete an inference check: "
                    f"{exc}"
                ),
                error_code=ProviderErrorCode.INVALID_CONFIGURATION,
                credential_mode=capability.credential_mode,
            )
        result = await self._connection_test_call(
            llm_service,
            model_id,
            model_config,
            stream_idle_timeout_seconds=configured.retry.stream_idle_timeout_seconds,
        )
        if isinstance(result, Success):
            return ProviderTestResponse(
                ok=True,
                protocol=protocol,
                model=model_id,
                message="Inference smoke test succeeded.",
                request_url=_address_called(
                    capability, model_config, [api_key, *secret_values.values()]
                ),
            )
        error = result.failure()
        return ProviderTestResponse(
            ok=False,
            protocol=protocol,
            model=model_id,
            message=_upstream_said(
                "The saved default model could not complete an inference check.",
                error,
            ),
            error_code=error.code,
            credential_mode=capability.credential_mode,
            model_failure=_model_failure(
                error,
                capability,
                model_config=model_config,
                credentials=[api_key, *secret_values.values()],
            ),
        )

    async def _run_provider_smoke_test(
        self,
        request: ProviderTestRequest,
        api_key: str | None,
        *,
        provider_capability: ProviderCapability,
    ) -> ProviderTestResponse:
        model_entry = request.model_entry
        configured = self._inference_config_reader()
        credential_ref = "provider_test_runtime_credential"
        model_config = project_model_entry(
            model_entry,
            api_key_ref=credential_ref if api_key else None,
        )
        config = _connection_test_config(
            configured, str(model_entry.model_id), model_config
        )
        secret_values = await with_secrets(self._read_secret_values)
        if api_key:
            secret_values[credential_ref] = api_key
        try:
            llm_service = await LLMRegistry(
                lambda: config,
                provider_registry=self._plugin_registry.provider_registry,
                secret_values_reader=lambda: secret_values,
            ).prepare(str(model_entry.model_id), chain=INSTANCE_CONFIGURATION_CHAIN)
        except ValueError as exc:
            return ProviderTestResponse(
                ok=False,
                protocol=model_entry.protocol,
                model=model_entry.model_name,
                message=(
                    "Inference smoke test failed: "
                    f"code={ProviderErrorCode.INVALID_CONFIGURATION.value} "
                    f"reason={exc} location=LLMRegistry.get"
                ),
                error_code=ProviderErrorCode.INVALID_CONFIGURATION,
                credential_mode=provider_capability.credential_mode,
            )
        result = await self._connection_test_call(
            llm_service,
            str(model_entry.model_id),
            model_config,
            stream_idle_timeout_seconds=configured.retry.stream_idle_timeout_seconds,
        )
        # `returns.Result` widens the captured value to the base class's
        # `_ValueType_co | _ErrorType_co` annotation when destructured via
        # `match Success(x)/Failure(x)` pattern capture, so branch on
        # `isinstance` and read through the correctly-typed `unwrap`
        # accessor instead.
        if isinstance(result, Success):
            completion = result.unwrap()
            return ProviderTestResponse(
                ok=True,
                protocol=model_entry.protocol,
                model=model_entry.model_name,
                message="Inference smoke test succeeded.",
                output=completion.content.strip(),
                request_url=_address_called(
                    provider_capability,
                    model_config,
                    [api_key, *secret_values.values()],
                ),
            )
        error = result.failure()
        return ProviderTestResponse(
            ok=False,
            protocol=model_entry.protocol,
            model=model_entry.model_name,
            message=_upstream_said(
                "Inference smoke test failed: "
                f"code={error.code.value} reason={error.summary} "
                f"location={error.location} context={error.context!r}",
                error,
            ),
            error_code=error.code,
            credential_mode=provider_capability.credential_mode,
            model_failure=_model_failure(
                error,
                provider_capability,
                model_config=model_config,
                credentials=[api_key, *secret_values.values()],
            ),
        )

    async def _connection_test_call(
        self,
        llm_service: ILLMService,
        model_id: str,
        model_config: ModelConfig,
        *,
        stream_idle_timeout_seconds: float,
    ) -> Result[ModelCompletion, ProviderError]:
        """A native Inference's request, bounded by the stream idle limit.

        The idle guardrail bounds the wait for the first streamed chunk and every
        gap after it; the backstop only ends a request that never settles. The
        calls it made are recorded, also when the person leaves before the answer.
        """

        calls = (
            ModelCall(
                model_id=model_id,
                failed=True,
                reason=InterruptedCallReason.INTERRUPTED,
            ),
        )
        try:
            result = await llm_service.complete(
                [
                    {
                        "role": MessageRole.SYSTEM,
                        "content": SETUP_PROVIDER_TEST_INSTRUCTIONS,
                    },
                    {"role": MessageRole.USER, "content": "hi"},
                ],
                deadline=create_local_deadline(SETUP_PROVIDER_TEST_BACKSTOP_SECONDS),
                stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                request_kwargs={**code_tool_request_kwargs()},
                model_name=model_id,
            )
            calls = _calls_made(model_id, result)
            return result
        finally:
            with CancelScope(shield=True):
                await to_thread.run_sync(self._record, model_config, calls)

    def _record(self, model_config: ModelConfig, calls: tuple[ModelCall, ...]) -> None:
        """Record the calls at the tested entry's price, which may never be saved."""

        if not calls:
            return
        model = with_listed_price(
            project_provider_model_metadata(model_config),
            self._plugin_registry.resolve_provider_capability,
        )
        self._record_calls(
            OutsideCalls(
                at=time(),
                calls=tuple(
                    call
                    if call.usage is None
                    else call.model_copy(
                        update={
                            "usage": price_recorded_usage(
                                call.usage, call.model_id, lambda _model: model
                            )
                        }
                    )
                    for call in calls
                ),
            )
        )


def _connection_test_config(
    configured: ExperimentConfig, model_id: str, model_config: ModelConfig
) -> ExperimentConfig:
    """The instance's inference config with the tested entry and the test's own limits.

    The test makes one provider call, so it reports what the provider did
    rather than retrying a stall, and asks for the reply cap a single tool
    call needs instead of a whole Step's. The provider adapter still lowers
    that cap to the model's stated maximum and an entry's own `max_tokens`
    still replaces it, as for a Step; nothing else of the request changes.
    """

    models = dict(configured.models)
    models[model_id] = model_config
    execution = configured.runtime.execution.model_copy(
        update={"max_output_tokens": SETUP_PROVIDER_TEST_MAX_OUTPUT_TOKENS}
    )
    return configured.model_copy(
        update={
            "models": models,
            "retry": configured.retry.model_copy(update={"max_attempts": 1}),
            "runtime": configured.runtime.model_copy(update={"execution": execution}),
        }
    )


def _calls_made(
    model_id: str, result: Result[ModelCompletion, ProviderError]
) -> tuple[ModelCall, ...]:
    answered = isinstance(result, Success)
    failed = result.unwrap().prior_attempts if answered else result.failure().calls()
    return (
        *(
            ModelCall(
                model_id=model_id, usage=item.usage, failed=True, reason=item.code
            )
            for item in failed
        ),
        *(
            (ModelCall(model_id=model_id, usage=result.unwrap().usage),)
            if answered
            else ()
        ),
    )


def _upstream_said(statement: str, error: ProviderError) -> str:
    """The statement, then what the provider answered when its adapter stated it."""

    stated = error.context.get(UPSTREAM_ERROR_KEY)
    if not isinstance(stated, dict):
        return statement
    upstream = UpstreamErrorText.model_validate(stated)
    return f"{statement} The provider said: {upstream.as_sentence()}"


def _address_called(
    capability: ProviderCapability,
    model_config: ModelConfig,
    credentials: Iterable[str | None],
) -> str | None:
    """The address a test request goes to, under the credential mask.

    A provider that searches with its inference protocol resolves one endpoint
    for both, so its own answer is used: it knows what an empty API base means.
    """

    address = ""
    if (
        capability.search_route_preparer is not None
        and capability.search_protocol is capability.wire_protocol
    ):
        try:
            route = capability.prepare_search_route(
                project_provider_model_metadata(model_config)
            )
        except ValueError:
            pass
        else:
            address = route.endpoint_identity
    if not address:
        base = (
            model_config.api_base or ""
        ).strip() or capability.resolve_default_base_url()
        if not base:
            return None
        address = f"{base.rstrip('/')}/{capability.debug_request_path}"
    try:
        address = str(httpx.URL(address).copy_with(username=None, password=None))
    except httpx.InvalidURL:
        pass  # Shown as it was entered, which is what the person has to correct.
    return masked_text(address, tuple(credentials))


def _model_failure(
    error: ProviderError,
    capability: ProviderCapability,
    *,
    model_config: ModelConfig,
    credentials: Iterable[str | None],
) -> DashboardModelFailureView:
    """What the provider answered and the address called, under the credential mask."""

    kept = tuple(credentials)
    stated = error.context.get(UPSTREAM_ERROR_KEY)
    upstream = (
        UpstreamErrorText.model_validate(stated) if isinstance(stated, dict) else None
    )
    raw_status = error.context.get("status")
    status = upstream.status if upstream is not None else None
    if (
        status is None
        and isinstance(raw_status, int)
        and not isinstance(raw_status, bool)
    ):
        status = raw_status
    shape = error.context.get("response_shape")
    # A request no upstream answered states its own cause, such as a refused
    # connection, where an answered one states the upstream's words.
    cause_type = error.context.get("cause_type")
    cause = error.context.get("details")
    elapsed_ms = error.context.get("elapsed_ms")
    raw_wait = error.context.get("stream_wait")
    timeout_wait = (
        ProviderStreamWait(raw_wait)
        if isinstance(raw_wait, str) and raw_wait in set(ProviderStreamWait)
        else None
    )
    raw_wait_seconds = error.context.get("timeout_seconds")
    return DashboardModelFailureView(
        code=error.code,
        category=error.category,
        elapsed_ms=float(elapsed_ms)
        if isinstance(elapsed_ms, int | float) and not isinstance(elapsed_ms, bool)
        else None,
        timeout_wait=timeout_wait,
        timeout_seconds=float(raw_wait_seconds)
        if timeout_wait is not None
        and isinstance(raw_wait_seconds, int | float)
        and not isinstance(raw_wait_seconds, bool)
        else None,
        upstream=None
        if upstream is None
        else masked_text(upstream.as_sentence(), kept),
        cause_type=cause_type if isinstance(cause_type, str) else None,
        cause=masked_text(cause, kept) if isinstance(cause, str) and cause else None,
        status=status,
        response_shape=shape if isinstance(shape, str) else None,
        request_url=_address_called(capability, model_config, kept),
    )


def _provider_capability(
    plugin_registry: PluginRegistry,
    provider_name: str,
) -> ProviderCapability:
    capability = plugin_registry.resolve_provider_capability(provider_name)
    if capability is None:
        # An unregistered provider name: this stand-in carries no executor and
        # decides nothing, and states the Chat Completions protocol only so the
        # test has a constructible capability to read. It admits any API base, so
        # the registry refuses the name and lists the providers to use instead.
        return ProviderCapability(
            provider_name=provider_name,
            wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
            supports_custom_base_url=True,
        )
    return capability
