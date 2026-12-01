"""Minimal immutable Actor-owned state foundations."""

from __future__ import annotations

from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.instance.dashboard_seen import InstanceDashboardSeenState
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.instance.setup import InstanceSetupState
from perdura.kernel.instance.webhooks import InstanceWebhookState
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.primitive.identities import InstanceId, LogPosition
from pydantic import BaseModel, ConfigDict

LOCAL_INSTANCE_ID = InstanceId("local")


class InstanceState(BaseModel):
    """The complete immutable instance state rebuilt from InstanceMessageLog."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    log_position: LogPosition = LogPosition(0)
    setup: InstanceSetupState = InstanceSetupState()
    settings: InstanceSettingsState
    contexts: ContextDirectory = ContextDirectory()
    dashboard_seen: InstanceDashboardSeenState = InstanceDashboardSeenState()
    plugins: InstancePluginState = InstancePluginState()
    gateways: InstanceGatewayState = InstanceGatewayState()
    webhooks: InstanceWebhookState = InstanceWebhookState()
    resources: ResourceState = ResourceState(scope=ResourceScope.INSTANCE)


__all__ = ["LOCAL_INSTANCE_ID", "InstanceState"]
