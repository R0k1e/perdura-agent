from __future__ import annotations

import pytest
from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    INSTANCE_CONTRIBUTION_OWNER,
    OwnerScopeKind,
    contribution_owner_chain,
)
from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    AccountUsageFetchResult,
    ProviderAuthStatus,
    ProviderCapability,
    ProviderCredentialMode,
    ProviderLoginStatus,
    ProviderModelConfig,
    ProviderSpec,
    WireProtocol,
)
from perdura.abi.plugin.provider_search import (
    ProviderSearchRequest,
    ProviderSearchRow,
)
from perdura.app.plugin_host.provider_registry import (
    ProviderRegistry,
)
from perdura.primitive.identities import ContextId


def test_provider_capability_defaults_to_no_custom_base_url_or_non_streaming() -> None:
    """ACE-005: an unset protocol capability declares neither support, so a
    validation boundary that trusts these fields fails closed by default."""
    cap = ProviderCapability(
        provider_name="acme",
        wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
    )
    assert cap.supports_custom_base_url is False
    assert cap.supports_non_streaming is False


async def _unused_search_executor(
    request: ProviderSearchRequest,
) -> tuple[ProviderSearchRow, ...]:
    del request
    return ()


def test_capability_refuses_a_search_executor_without_a_search_protocol() -> None:
    """WIRE-001: a half-declaration is refused at construction, not accepted
    and ignored -- an ignored declaration is the defect class these two fields
    exist to remove."""
    with pytest.raises(ValueError, match="search_executor requires search_protocol"):
        ProviderCapability(
            provider_name="acme",
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
            search_executor=_unused_search_executor,
        )


def test_capability_refuses_a_search_protocol_without_a_search_executor() -> None:
    """The same refusal in the other direction: a protocol declared for an
    executor that does not exist states nothing about anything."""
    with pytest.raises(ValueError, match="search_protocol requires search_executor"):
        ProviderCapability(
            provider_name="acme",
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
            search_protocol=WireProtocol.OPENAI_RESPONSES,
        )


def test_capability_refuses_a_declaration_without_a_wire_protocol() -> None:
    """WIRE-001: there is no default protocol; a capability that does not say
    what it speaks is not constructible."""
    with pytest.raises(ValueError, match="wire_protocol"):
        ProviderCapability.model_validate({"provider_name": "acme"})


def test_capability_refuses_an_independently_declared_debug_request_path() -> None:
    with pytest.raises(ValueError):
        ProviderCapability.model_validate(
            {
                "provider_name": "acme",
                "wire_protocol": WireProtocol.OPENAI_RESPONSES,
                "debug_request_path": "anything",
            }
        )


@pytest.mark.parametrize(
    "field_name",
    [
        "model_name",
        "provider",
        "api_base",
        "api_key",
        "args",
        "stream",
        "reasoning_effort",
        "input_price_per_1m",
        "output_price_per_1m",
        "cached_input_price_per_1m",
    ],
)
def test_provider_model_config_rejects_args_shadowing_any_declared_field(
    field_name: str,
) -> None:
    """ACE-007: this is the structural guardrail behind the live incident --
    `args.base_url` silently shadowing `api_base` -- so it must hold for
    every declared field, not just the one that was live-incident-tested."""
    with pytest.raises(ValueError, match=field_name):
        ProviderModelConfig(
            model_name="gpt-test",
            provider="acme",
            args={field_name: "shadow-value"},
        )


def test_provider_model_config_rejects_args_shadow_case_insensitively() -> None:
    with pytest.raises(ValueError, match="Api_Base"):
        ProviderModelConfig(
            model_name="gpt-test",
            provider="acme",
            args={"Api_Base": "shadow-value"},
        )


def test_provider_model_config_accepts_non_colliding_args_keys() -> None:
    """An `args` key that names no declared field is the ordinary, still-open
    passthrough escape hatch (e.g. transport/reasoning options no typed field
    covers) -- only a collision with a declared field name is rejected."""
    config = ProviderModelConfig(
        model_name="gpt-test",
        provider="acme",
        args={"transport": "http", "reasoning": {"effort": "medium"}},
    )
    assert config.args == {"transport": "http", "reasoning": {"effort": "medium"}}


def test_descriptor_defaults_to_unknown_without_runtime_auth_probe() -> None:
    cap = ProviderCapability(
        provider_name="acme",
        wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
    )
    descriptor = cap.descriptor()
    assert descriptor.login_status is ProviderLoginStatus.UNKNOWN
    assert descriptor.auth_file_path is None


def test_catalog_descriptor_never_invokes_runtime_auth_status_provider() -> None:
    calls: list[None] = []

    def status() -> ProviderAuthStatus:
        calls.append(None)
        return ProviderAuthStatus(
            auth_file_path="/home/u/.acme/auth.json",
            login_status=ProviderLoginStatus.LOGGED_IN,
        )

    cap = ProviderCapability(
        provider_name="acme",
        wire_protocol=WireProtocol.ANTHROPIC_MESSAGES,
        credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
        auth_status_provider=status,
    )
    descriptor = cap.descriptor()
    assert descriptor.auth_file_path is None
    assert descriptor.login_status is ProviderLoginStatus.UNKNOWN
    assert calls == []
    probe = cap.auth_status_provider
    assert probe is not None
    runtime_status = probe()
    assert runtime_status.login_status is ProviderLoginStatus.LOGGED_IN
    assert runtime_status.auth_file_path == "/home/u/.acme/auth.json"
    assert calls == [None]


def test_provider_registry_resolves_capability_per_provider_name() -> None:
    registry = ProviderRegistry()
    registry.register(
        ProviderSpec(
            name="family",
            provider_names=("alpha", "beta"),
            capabilities=(
                ProviderCapability(
                    provider_name="beta",
                    wire_protocol=WireProtocol.OPENAI_RESPONSES,
                    credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
                    auth_label="Codex subscription",
                    auth_copy="Configured through local subscription login.",
                    requires_api_key=False,
                    accepts_auth_file=True,
                    account_usage_access_mode=(
                        AccountUsageAccessMode.LOCAL_SUBSCRIPTION
                    ),
                    account_usage_fetcher=lambda request: AccountUsageFetchResult(),
                ),
            ),
            description="family provider",
            factory=lambda config, model_name, tracer: None,
        ),
        owner="instance:instance:contract-fixture:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )

    alpha = registry.resolve_capability("alpha", chain=INSTANCE_CONFIGURATION_CHAIN)
    beta = registry.resolve_capability("beta", chain=INSTANCE_CONFIGURATION_CHAIN)

    assert alpha is not None
    assert alpha.provider_name == "alpha"
    assert alpha.credential_mode is ProviderCredentialMode.API_KEY
    assert alpha.auth_label == "API key"
    assert alpha.requires_api_key is True
    assert alpha.supports_account_usage is False
    assert beta is not None
    assert beta.provider_name == "beta"
    assert beta.credential_mode is ProviderCredentialMode.LOCAL_SUBSCRIPTION
    assert beta.auth_copy == "Configured through local subscription login."
    assert beta.accepts_auth_file is True
    assert beta.supports_account_usage is True
    assert beta.account_usage_access_mode is AccountUsageAccessMode.LOCAL_SUBSCRIPTION


def test_provider_registry_owns_settings_descriptor_projection() -> None:
    registry = ProviderRegistry()
    registry.register(
        ProviderSpec(
            name="family",
            provider_names=("alpha", "beta"),
            catalog_provider_names=("beta",),
            capabilities=(
                ProviderCapability(
                    provider_name="beta",
                    wire_protocol=WireProtocol.ANTHROPIC_MESSAGES,
                    credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
                    auth_label="Claude Code subscription",
                    auth_copy="Configured through local subscription login.",
                    requires_api_key=False,
                    accepts_auth_file=True,
                    account_usage_access_mode=(
                        AccountUsageAccessMode.LOCAL_SUBSCRIPTION
                    ),
                    account_usage_fetcher=lambda request: AccountUsageFetchResult(),
                ),
            ),
            description="family provider",
            factory=lambda config, model_name, tracer: None,
        ),
        owner="instance:instance:contract-fixture:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )

    descriptors = registry.list_provider_descriptors(chain=INSTANCE_CONFIGURATION_CHAIN)

    assert len(descriptors) == 1
    descriptor = descriptors[0]
    assert descriptor.name == "beta"
    assert descriptor.auth_mode is ProviderCredentialMode.LOCAL_SUBSCRIPTION
    assert descriptor.auth_label == "Claude Code subscription"
    assert descriptor.auth_copy == "Configured through local subscription login."
    assert descriptor.requires_api_key is False
    assert descriptor.accepts_auth_file is True
    assert (
        descriptor.account_usage_access_mode
        is AccountUsageAccessMode.LOCAL_SUBSCRIPTION
    )


@pytest.mark.parametrize(
    "removed_provider",
    (
        "azure",
        "deepseek",
        "google",
        "kimi-coding",
        "nvidia",
        "nous",
        "openrouter",
        "qwen-oauth",
        "xai",
        "ollama",
        "local",
        "vllm",
    ),
)
def test_removed_provider_names_are_not_registered(removed_provider: str) -> None:
    registry = build_test_provider_registry()

    assert (
        registry.resolve_capability(
            removed_provider,
            chain=INSTANCE_CONFIGURATION_CHAIN,
        )
        is None
    )


def test_subscription_providers_declare_auth_hints_and_resolver() -> None:
    registry = build_test_provider_registry()

    for provider in ("openai-codex", "claude-code"):
        capability = registry.resolve_capability(
            provider, chain=INSTANCE_CONFIGURATION_CHAIN
        )
        assert capability is not None
        assert capability.login_hint
        assert capability.quick_setup_hint
        assert capability.auth_state_resolver is not None


def test_builtin_provider_registry_exposes_sandbox_env_mutator() -> None:
    registry = build_test_provider_registry()

    litellm_spec = registry.require("openai", chain=INSTANCE_CONFIGURATION_CHAIN)

    assert litellm_spec.sandbox_env_mutator is not None


def test_default_base_url_uses_the_declared_capability() -> None:
    registry = build_test_provider_registry()
    descriptors = {
        descriptor.name: descriptor
        for descriptor in registry.list_provider_descriptors(
            chain=INSTANCE_CONFIGURATION_CHAIN
        )
    }

    for provider in ("anthropic", "openai", "responses"):
        assert descriptors[provider].default_api_base_url is None
    assert (
        descriptors["openai-codex"].default_api_base_url
        == "https://chatgpt.com/backend-api/codex"
    )
    assert descriptors["claude-code"].default_api_base_url is None


def _scoped_spec(name: str, provider_name: str) -> ProviderSpec:
    return ProviderSpec(
        name=name,
        provider_names=(provider_name,),
        description=f"{name} fixture",
        factory=lambda config, model_name, tracer: None,
    )


def test_two_scopes_may_contribute_the_same_provider_spec() -> None:
    registry = ProviderRegistry()
    context_scope = (OwnerScopeKind.CONTEXT, "context-1")

    registry.register(
        _scoped_spec("acme", "acme-v1"),
        owner="instance:instance:acme:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry.register(
        _scoped_spec("acme", "acme-v2"),
        owner="context:context-1:acme:2.0.0",
        scope=context_scope,
    )

    chain = contribution_owner_chain(context_lineage=(ContextId("context-1"),))
    assert registry.require("acme-v2", chain=chain).name == "acme"
    assert registry.get("acme-v2", chain=INSTANCE_CONFIGURATION_CHAIN) is None
    assert registry.get("acme-v1", chain=INSTANCE_CONFIGURATION_CHAIN) is not None


def test_one_scope_rejects_the_same_provider_spec_twice() -> None:
    registry = ProviderRegistry()
    registry.register(
        _scoped_spec("acme", "acme-v1"),
        owner="instance:instance:acme:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )

    with pytest.raises(ValueError, match="duplicate provider spec"):
        registry.register(
            _scoped_spec("acme", "acme-other"),
            owner="instance:instance:other:1.0.0",
            scope=INSTANCE_CONTRIBUTION_OWNER,
        )


def test_the_nearest_scope_answers_one_configured_provider_name() -> None:
    registry = ProviderRegistry()
    context_scope = (OwnerScopeKind.CONTEXT, "context-1")
    instance_spec = _scoped_spec("acme", "acme")
    context_spec = _scoped_spec("acme", "acme")

    registry.register(
        instance_spec,
        owner="instance:instance:acme:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry.register(
        context_spec, owner="context:context-1:acme:2.0.0", scope=context_scope
    )

    chain = contribution_owner_chain(context_lineage=(ContextId("context-1"),))
    assert registry.require("acme", chain=chain) is context_spec
    assert registry.require("acme", chain=INSTANCE_CONFIGURATION_CHAIN) is instance_spec


def test_releasing_an_owner_frees_its_scope_for_the_next_version() -> None:
    registry = ProviderRegistry()
    context_scope = (OwnerScopeKind.CONTEXT, "context-1")
    registry.register(
        _scoped_spec("acme", "acme"),
        owner="context:context-1:acme:1.0.0",
        scope=context_scope,
    )

    registry.release_owner("context:context-1:acme:1.0.0")
    registry.register(
        _scoped_spec("acme", "acme"),
        owner="context:context-1:acme:2.0.0",
        scope=context_scope,
    )

    chain = contribution_owner_chain(context_lineage=(ContextId("context-1"),))
    assert registry.specs_for_owner("context:context-1:acme:1.0.0") == ()
    assert len(registry.specs_for_owner("context:context-1:acme:2.0.0")) == 1
    assert registry.require("acme", chain=chain).name == "acme"
