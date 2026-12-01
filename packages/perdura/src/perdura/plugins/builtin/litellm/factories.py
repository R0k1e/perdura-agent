"""Build a LiteLLM provider only when its runtime surface is demanded."""

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.provider import ProviderCapability, ProviderSpec, WireProtocol
from perdura.plugins.builtin.litellm.metadata import METADATA
from perdura.plugins.builtin.litellm.search import prepare_litellm_search_route
from perdura.plugins.builtin.litellm.service import (
    build_litellm_service,
    litellm_anthropic_messages_search,
    litellm_chat_completions_search,
    litellm_media_capabilities,
    litellm_model_price,
    litellm_responses_search,
)
from perdura.primitive.sdk_environment import configure_litellm_environment


def build_provider(ctx: PluginRuntimeContext) -> ProviderSpec:
    del ctx
    search_executors = {
        WireProtocol.ANTHROPIC_MESSAGES: litellm_anthropic_messages_search,
        WireProtocol.OPENAI_CHAT_COMPLETIONS: litellm_chat_completions_search,
        WireProtocol.OPENAI_RESPONSES: litellm_responses_search,
    }
    capabilities = tuple(
        ProviderCapability.model_validate(
            {
                **metadata.model_dump(exclude={"runtime_methods"}),
                "media_capability_resolver": litellm_media_capabilities,
                "model_price_resolver": litellm_model_price,
                "search_executor": search_executors[metadata.wire_protocol],
                "search_route_preparer": prepare_litellm_search_route,
            }
        )
        for metadata in METADATA.capabilities
    )
    return ProviderSpec.model_validate(
        {
            **METADATA.model_dump(
                exclude={"capabilities", "sandbox_env_mutator", "implementations"}
            ),
            "capabilities": capabilities,
            "sandbox_env_mutator": configure_litellm_environment,
            "factory": build_litellm_service,
        }
    )
