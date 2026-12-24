"""Pure IM provider projections over an explicit Gateway registry source."""

from __future__ import annotations

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.plugin.gateway import (
    GatewayRestoredAdapterContext,
    GatewaySpecSource,
    GatewayStartupAdapterContext,
    IMAdapter,
    IMCapability,
    IMIngressMechanism,
    IMProviderSpec,
    IMSetupContract,
    IMSetupField,
    IMSetupMode,
    IMSetupStep,
    IngressQueuesConfig,
)
from perdura.abi.plugin.security import (
    SecretResolverPort,
)
from perdura.abi.plugin.ui import plugin_display_name


def list_im_provider_specs(
    registry: GatewaySpecSource,
) -> tuple[IMProviderSpec, ...]:
    return registry.list_gateway_specs()


def supports_restored_im_adapter(registry: GatewaySpecSource, platform: str) -> bool:
    """Whether this gateway delegates persistent transport to the IM runtime."""

    return registry.require_gateway_spec(platform).build_restored_adapter is not None


def get_im_setup_contract(
    registry: GatewaySpecSource,
    platform: str,
) -> IMSetupContract:
    return build_setup_contract(registry.require_gateway_spec(platform))


def list_im_setup_contracts(
    registry: GatewaySpecSource,
) -> tuple[IMSetupContract, ...]:
    return tuple(
        build_setup_contract(spec)
        for spec in sorted(
            list_im_provider_specs(registry),
            key=lambda item: (not _startup_supported(item), item.platform),
        )
    )


def _startup_supported(spec: IMProviderSpec) -> bool:
    return spec.build_startup_adapter is not None


def build_setup_contract(spec: IMProviderSpec) -> IMSetupContract:
    setup_fields = tuple(
        IMSetupField.model_validate(field.model_dump(mode="python"))
        for field in spec.setup_fields
    )
    return IMSetupContract(
        platform=spec.platform,
        display_name=plugin_display_name(spec.platform),
        setup_mode=IMSetupMode(spec.setup_mode.value),
        startup_supported=_startup_supported(spec),
        fields=setup_fields,
        setup_steps=_build_setup_steps(spec),
        known_limitations=spec.known_limitations,
        ingress_mechanisms=_build_ingress_mechanisms(spec),
        inbound_supported=_supports_inbound(spec),
        outbound_supported=_supports_outbound(spec),
        attachment_supported=_supports_attachments(spec),
        reply_addressable=_reply_addressable(spec),
    )


def _build_ingress_mechanisms(
    spec: IMProviderSpec,
) -> tuple[IMIngressMechanism, ...]:
    if spec.ingress_mechanisms:
        return tuple(sorted(spec.ingress_mechanisms, key=lambda item: item.value))
    if spec.setup_mode is IMSetupMode.WEBHOOK:
        return (IMIngressMechanism.WEBHOOK,)
    if spec.setup_mode is IMSetupMode.IMAP_SMTP:
        return (IMIngressMechanism.IMAP_IDLE,)
    if spec.setup_mode in {IMSetupMode.WEBSOCKET, IMSetupMode.QR}:
        return (IMIngressMechanism.LONG_LIVED_STREAM,)
    if spec.setup_mode is IMSetupMode.PUBSUB:
        return (IMIngressMechanism.LONG_LIVED_STREAM,)
    return (IMIngressMechanism.POLLING,)


def _supports_inbound(spec: IMProviderSpec) -> bool:
    return IMCapability.INBOUND_EVENTS in spec.capabilities


def _supports_outbound(spec: IMProviderSpec) -> bool:
    return IMCapability.OUTBOUND_SEND in spec.capabilities


def _supports_attachments(spec: IMProviderSpec) -> bool:
    return bool(spec.supported_media)


def _reply_addressable(spec: IMProviderSpec) -> bool:
    return IMCapability.THREADS in spec.capabilities


def _build_setup_steps(spec: IMProviderSpec) -> tuple[IMSetupStep, ...]:
    return tuple(
        IMSetupStep(title=f"Step {index}", detail=instruction)
        for index, instruction in enumerate(spec.user_instructions, start=1)
    )


def persist_runtime_im_config(
    registry: GatewaySpecSource,
    platform: str,
    args: dict[str, object],
) -> dict[str, object]:
    spec = registry.require_gateway_spec(platform)
    builder = spec.persist_runtime_config
    if builder is None:
        raise OperationRefused(
            "im.profile.start: this platform cannot be started from here.",
            details={"platform": platform},
        )
    return builder(args)


def build_restored_im_adapter(
    registry: GatewaySpecSource,
    platform: str,
    config: dict[str, object],
    *,
    secret_resolver: SecretResolverPort,
    ingress_queues: IngressQueuesConfig,
    public_base_url: str = "",
    connection_name: str = "",
) -> IMAdapter:
    spec = registry.require_gateway_spec(platform)
    builder = spec.build_restored_adapter
    if builder is None:
        raise ValueError(f"unsupported restored IM platform {platform!r}")
    return builder(
        config,
        GatewayRestoredAdapterContext(
            secret_resolver=secret_resolver,
            public_base_url=public_base_url,
            connection_name=connection_name,
            ingress_queues=ingress_queues,
        ),
    )


def build_startup_im_adapter(
    registry: GatewaySpecSource,
    platform: str,
    args: dict[str, object],
    *,
    ingress_queues: IngressQueuesConfig,
    public_base_url: str = "",
) -> IMAdapter:
    spec = registry.require_gateway_spec(platform)
    builder = spec.build_startup_adapter
    if builder is None:
        raise ValueError(f"startup IM platform is not supported {platform!r}")
    return builder(
        args,
        GatewayStartupAdapterContext(
            public_base_url=public_base_url,
            ingress_queues=ingress_queues,
        ),
    )
