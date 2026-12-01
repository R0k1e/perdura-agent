from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declaration_document import (
    PluginProviderCallback,
    PluginProviderCapabilityMetadata,
    PluginProviderMetadata,
    PluginProviderSurfaceDocument,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    AccountUsageFetchResult,
    AccountUsageSnapshot,
    AccountUsageWindow,
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ProviderAccountUsageRequest,
    ProviderCapability,
    ProviderCredentialMode,
    ProviderError,
    ProviderInferenceConfig,
    ProviderSpec,
    UsageMetrics,
    WireProtocol,
)
from returns.result import Result, Success


class ExampleProviderService(ILLMService):
    async def complete(
        self,
        messages: Sequence[LLMMessage],
        **kwargs: object,
    ) -> Result[ModelCompletion, ProviderError]:
        del messages, kwargs
        return Success(
            ModelCompletion(
                content="example provider output",
                usage=UsageMetrics(),
                finish_reason="stop",
            )
        )


def _build_example_provider(
    config: ProviderInferenceConfig,
    model_name: str,
) -> ILLMService:
    del config, model_name
    return ExampleProviderService()


def _account_usage(
    request: ProviderAccountUsageRequest,
) -> AccountUsageFetchResult:
    del request
    return AccountUsageFetchResult(
        snapshot=AccountUsageSnapshot(
            provider="example-provider",
            source="example-provider-plugin",
            fetched_at=0.0,
            windows=(
                AccountUsageWindow(
                    label="daily requests",
                    used_percent=12.5,
                    detail="Example static quota snapshot.",
                ),
            ),
            details=("Returned by the provider plugin capability.",),
        )
    )


METADATA = PluginProviderMetadata(
    name="example_provider",
    provider_names=("example-provider",),
    catalog_provider_names=("example-provider",),
    capabilities=(
        PluginProviderCapabilityMetadata(
            provider_name="example-provider",
            credential_mode=ProviderCredentialMode.API_KEY,
            auth_label="Example API key",
            auth_copy="This provider uses a direct endpoint and API key.",
            requires_api_key=True,
            accepts_auth_file=False,
            account_usage_access_mode=AccountUsageAccessMode.API_KEY,
            runtime_methods=frozenset({PluginProviderCallback.ACCOUNT_USAGE_FETCHER}),
            supports_prompt_cache=True,
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
            debug_default_base_url="https://api.example.invalid/v1",
        ),
    ),
    description="Example default inference provider plugin.",
    tokenizer_label="Example tokenizer",
)


def build_provider(ctx: PluginRuntimeContext) -> ProviderSpec:
    del ctx
    capabilities = tuple(
        ProviderCapability(
            **metadata.model_dump(exclude={"runtime_methods"}),
            account_usage_fetcher=_account_usage,
        )
        for metadata in METADATA.capabilities
    )
    return ProviderSpec(
        **METADATA.model_dump(
            exclude={"capabilities", "sandbox_env_mutator", "implementations"}
        ),
        capabilities=capabilities,
        factory=_build_example_provider,
    )


def register(ctx: PluginContext) -> None:
    ctx.declare_provider_surface(
        PluginProviderSurfaceDocument(
            factory=PluginCallableReference(
                module="dev.perdura/plugin.py", attribute="build_provider"
            ),
            metadata=METADATA,
        )
    )
