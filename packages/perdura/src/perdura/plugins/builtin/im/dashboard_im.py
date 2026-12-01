"""Host-managed Dashboard IM declaration."""

from __future__ import annotations

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMDeliveryTransport,
    IMProviderSpec,
    IMSetupMode,
)


def build_dashboard_im_spec() -> IMProviderSpec:
    """Declare the local ledger-backed Dashboard as a built-in IM."""

    return IMProviderSpec(
        platform=DASHBOARD_PLATFORM,
        connect_tool_name="",
        connect_description="Dashboard sessions are owned by the host runtime.",
        connect_signature="",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=5.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
        delivery_transport=IMDeliveryTransport.LOCAL_LEDGER,
        delivery_supports_idempotency=True,
        capabilities=frozenset({IMCapability.OUTBOUND_SEND}),
        setup_mode=IMSetupMode.LOCAL_DB,
        post_connect_discovery="Dashboard sessions are created with their owning Run.",
    )


__all__ = ["build_dashboard_im_spec"]
