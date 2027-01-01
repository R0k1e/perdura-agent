from __future__ import annotations

from collections.abc import AsyncIterator

from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declaration_document import (
    PluginGatewayCallback,
    PluginGatewayMetadata,
    PluginGatewaySurfaceDocument,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    GatewayRestoredAdapterContext,
    GatewayStartupAdapterContext,
    IMCapability,
    IMEvent,
    IMIngressMechanism,
    IMMediaKind,
    IMMessageRef,
    IMProviderSpec,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    IMSetupField,
    IMSetupMode,
)
from perdura.abi.plugin.module_reference import PluginCallableReference


class ExampleIMAdapter:
    def __init__(self, connection_name: str = "main") -> None:
        self._connection_name = connection_name

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def __aenter__(self) -> ExampleIMAdapter:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    async def send(self, request: IMSendRequest) -> IMSendResult:
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                platform="example_gateway",
                connection_name=self._connection_name,
                chat_id=request.chat_id,
            ),
            raw={},
        )

    async def events(self) -> AsyncIterator[IMEvent]:
        for event in ():
            yield event


def _build_adapter(connection_name: str) -> ExampleIMAdapter:
    return ExampleIMAdapter(connection_name=connection_name)


def build_startup_adapter(
    args: dict[str, object],
    context: GatewayStartupAdapterContext,
) -> ExampleIMAdapter:
    del context
    connection_name = str(args.get("name") or "main")
    return _build_adapter(connection_name)


def build_restored_adapter(
    args: dict[str, object],
    context: GatewayRestoredAdapterContext,
) -> ExampleIMAdapter:
    del args
    return _build_adapter(context.connection_name)


METADATA = PluginGatewayMetadata(
    delivery_policy=DeliveryPolicy(
        timeout_seconds=10.0,
        max_attempts=2,
        backoff_seconds=(1.0,),
    ),
    platform="example_gateway",
    connect_tool_name="connect",
    connect_description="Use the example gateway profile to resolve concrete session handles.",
    connect_signature="await profile.sessions() -> list[IMSessionHandle(...)]",
    capabilities=frozenset(
        {
            IMCapability.INBOUND_EVENTS,
            IMCapability.OUTBOUND_SEND,
        }
    ),
    supported_media=frozenset({IMMediaKind.FILE, IMMediaKind.IMAGE}),
    ingress_mechanisms=frozenset(
        {
            IMIngressMechanism.POLLING,
            IMIngressMechanism.WEBHOOK,
        }
    ),
    setup_hint="Example provider for plugin authors.",
    setup_mode=IMSetupMode.CREDENTIAL,
    required_user_inputs=("token",),
    secret_inputs=("token",),
    user_instructions=(
        "Create the provider token in the vendor console.",
        "Save the token through plugin config instead of pasting it in chat.",
    ),
    agent_actions=(
        "Use the setup contract to explain the required token field.",
        "After setup completes, ask the user for one hello message and resolve sessions from the configured profile.",
    ),
    setup_fields=(
        IMSetupField(
            key="token",
            label="Bot token",
            required=True,
            secret=True,
            helper="Used for both setup smoke tests and runtime delivery.",
        ),
        IMSetupField(
            key="webhook_secret",
            label="Webhook secret",
            secret=True,
            advanced=True,
            helper="Optional signing secret for webhook ingress.",
        ),
    ),
    known_limitations=(
        "This example omits vendor-specific session discovery details.",
    ),
    status_probe="Send one hello message after connect to verify inbound delivery.",
    runtime_methods=frozenset(
        {
            PluginGatewayCallback.BUILD_STARTUP_ADAPTER,
            PluginGatewayCallback.BUILD_RESTORED_ADAPTER,
        }
    ),
)


def build_gateway(ctx: PluginRuntimeContext) -> IMProviderSpec:
    del ctx
    return IMProviderSpec(
        **{
            field: getattr(METADATA, field)
            for field in PluginGatewayMetadata.model_fields
            if field != "runtime_methods"
        },
        build_startup_adapter=build_startup_adapter,
        build_restored_adapter=build_restored_adapter,
    )


def register(ctx: PluginContext) -> None:
    ctx.declare_gateway_surface(
        PluginGatewaySurfaceDocument(
            factory=PluginCallableReference(
                module="dev.perdura/plugin.py", attribute="build_gateway"
            ),
            metadata=METADATA,
        )
    )
