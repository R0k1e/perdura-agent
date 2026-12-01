"""Unit tests for host registries.

Test IDs: RRG-17 ~ RRG-18
"""

from __future__ import annotations

from unittest.mock import MagicMock

from helpers.config_service import build_test_runtime_config
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    INSTANCE_CONTRIBUTION_OWNER,
)
from perdura.abi.plugin.provider import (
    ProviderSpec,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.plugin_host.provider_registry import (
    ProviderRegistry,
)
from perdura.app.plugin_host.secret_resolver import (
    SecretResolver,
)
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.kernel.execution.profile_config import ModelConfig

# ── LLMRegistry / SecretResolver ────────────────────────────────────────────────


class TestPlatformServices:
    def _make_config(self) -> ExperimentConfig:
        return ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="test-model",
            models={
                "test-model": ModelConfig(
                    model_name="test-model",
                    provider="test-provider",
                ),
                "temp-model": ModelConfig(
                    model_name="temp-model",
                    provider="test-provider",
                ),
            },
        )

    def _make_provider_registry(self) -> ProviderRegistry:
        registry = ProviderRegistry()
        registry.register(
            ProviderSpec(
                name="test",
                provider_names=("test-provider",),
                factory=lambda config, model_name: MagicMock(
                    config=config,
                    model_name=model_name,
                ),
            ),
            owner="instance:instance:test:1.0.0",
            scope=INSTANCE_CONTRIBUTION_OWNER,
        )
        return registry

    def test_rrg17_register_and_resolve_secret(self):
        """RRG-17: a secret name resolves through the owner-scoped secret reader."""
        secrets = {"API_KEY": "s3cr3t"}  # pragma: allowlist secret
        resolver = SecretResolver(resolve_instance_secret=secrets.get)
        assert resolver.resolve("API_KEY") == "s3cr3t"

    def test_rrg18_llm_registry_returns_cached_service(self):
        """RRG-18: LLMRegistry caches per-model LiteLLMService instances."""
        config = self._make_config()
        registry = LLMRegistry(
            lambda: config,
            provider_registry=self._make_provider_registry(),
            secret_values_reader=lambda: {},
        )
        assert registry.get(
            "temp-model", chain=INSTANCE_CONFIGURATION_CHAIN
        ) is registry.get("temp-model", chain=INSTANCE_CONFIGURATION_CHAIN)
