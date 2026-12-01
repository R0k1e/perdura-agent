from __future__ import annotations

from types import SimpleNamespace

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMIngressMechanism,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
)
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)


def _fake_spec(*, platform: str, startup_adapter: bool = False) -> IMProviderSpec:
    return IMProviderSpec(
        delivery_policy=DeliveryPolicy(
            timeout_seconds=1.0, max_attempts=1, backoff_seconds=()
        ),
        platform=platform,
        connect_tool_name="connect",
        connect_description="connect to platform",
        connect_signature="profile.connect()",
        capabilities=frozenset(
            {IMCapability.INBOUND_EVENTS, IMCapability.OUTBOUND_SEND}
        ),
        ingress_mechanisms=frozenset({IMIngressMechanism.WEBHOOK}),
        setup_hint=f"Set up {platform}",
        setup_mode=IMSetupMode.CREDENTIAL,
        required_user_inputs=("api_key",),
        secret_inputs=("api_key",),
        user_instructions=(f"Collect {platform} token",),
        agent_actions=(),
        setup_fields=(
            IMSetupField(
                key="api_key",
                label="API Key",
                required=True,
                secret=True,
            ),
        ),
        known_limitations=(),
        build_startup_adapter=(lambda _args, _ctx: None) if startup_adapter else None,
    )


class _FakePluginRegistry:
    def __init__(self, specs: tuple[IMProviderSpec, ...]) -> None:
        self._specs = specs

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return self._specs


def test_im_session_contracts_project_fields_for_api_layer() -> None:
    coordinator = GatewaySetupCoordinator(
        configuration=SimpleNamespace(),
        plugin_registry=_FakePluginRegistry(
            (
                _fake_spec(platform="manual", startup_adapter=False),
                _fake_spec(platform="streaming", startup_adapter=True),
            )
        ),
        session_registry=GatewaySetupSessionRegistry(),
    )
    contracts = {
        contract.platform: contract for contract in coordinator.gateway_contracts()
    }

    manual = contracts["manual"]
    streaming = contracts["streaming"]

    assert manual.platform == "manual"
    assert manual.setup_mode is IMSetupMode.CREDENTIAL
    assert manual.startup_supported is False
    assert tuple(item.value for item in manual.ingress_mechanisms) == (
        IMIngressMechanism.WEBHOOK.value,
    )
    assert tuple(item.value for item in manual.supported_media) == ()
    assert manual.inbound_supported is True
    assert manual.outbound_supported is True
    assert manual.attachment_supported is False
    assert manual.fields[0].key == "api_key"
    assert manual.fields[0].required is True

    assert streaming.startup_supported is True
    assert streaming.platform == "streaming"
    assert streaming.setup_mode is IMSetupMode.CREDENTIAL
    assert streaming.inbound_supported is True
    assert manual.reply_addressable is False
    assert streaming.reply_addressable is False
