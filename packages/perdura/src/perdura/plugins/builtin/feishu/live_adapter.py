"""The live Feishu gateway: adapter construction and connectivity proof.

This is the Feishu plugin's implementation module. It loads ``lark_oapi``
through the adapter, so the provider declaration names it by reference and the
Host resolves it the first time a Feishu gateway connects or verifies.
"""

from __future__ import annotations

from perdura.abi.plugin.gateway import (
    GatewayRestoredAdapterContext,
    GatewayStartupAdapterContext,
    IMAdapter,
    IMConnectivityProof,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.plugins.builtin.feishu.adapter import (
    FeiShuAdapter,
    verify_feishu_connectivity,
)
from perdura.plugins.gateway.common.provider_helpers import optional_str, secret_arg
from returns.result import Failure, Result, Success


def build_startup_adapter(
    args: dict[str, object],
    context: GatewayStartupAdapterContext,
    *,
    egress: HostConfiguredEgressFactory,
) -> IMAdapter:
    return FeiShuAdapter(
        egress=egress,
        app_id=optional_str(args, "app_id") or None,
        app_secret=optional_str(args, "app_secret") or None,
        encrypt_key=optional_str(args, "encrypt_key"),
        verification_token=optional_str(args, "verification_token"),
        connection_name=optional_str(args, "name") or "main",
        queue_config=context.ingress_queues.feishu,
        brand=optional_str(args, "brand"),
    )


def build_restored_adapter(
    config: dict[str, object],
    context: GatewayRestoredAdapterContext,
    *,
    egress: HostConfiguredEgressFactory,
) -> IMAdapter:
    return FeiShuAdapter(
        egress=egress,
        app_id=context.secret_resolver.resolve_persisted_secret_arg(
            secret_arg(config, "app_id", caller="gateway.restore")
        ),
        app_secret=context.secret_resolver.resolve_persisted_secret_arg(
            secret_arg(config, "app_secret", caller="gateway.restore")
        ),
        encrypt_key=context.secret_resolver.resolve_persisted_secret_arg(
            secret_arg(config, "encrypt_key", caller="gateway.restore")
        )
        if config.get("encrypt_key") is not None
        else "",
        verification_token=context.secret_resolver.resolve_persisted_secret_arg(
            secret_arg(config, "verification_token", caller="gateway.restore")
        )
        if config.get("verification_token") is not None
        else "",
        connection_name=context.connection_name,
        queue_config=context.ingress_queues.feishu,
        brand=optional_str(config, "brand"),
    )


async def verify_connectivity(
    fields: dict[str, object],
) -> Result[IMConnectivityProof, str]:
    result = await verify_feishu_connectivity(
        str(fields.get("app_id") or ""),
        str(fields.get("app_secret") or ""),
    )
    if isinstance(result, Failure):
        return result
    proof = result.unwrap()
    return Success(
        proof.model_copy(
            update={
                "summary": (
                    f"{proof.summary} Setup completion starts the backend runtime; "
                    "activation then greets the person who scanned the QR."
                )
            }
        )
    )


__all__ = [
    "build_restored_adapter",
    "build_startup_adapter",
    "verify_connectivity",
]
