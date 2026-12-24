"""Read-only operator projection of one Run's admitted configuration evidence."""

from __future__ import annotations

from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginBinding
from perdura.abi.plugin.permission import PermissionConfiguration
from perdura.primitive.identities import PluginName, SecretName, SecretRevision
from pydantic import BaseModel, ConfigDict, model_validator


class _SnapshotView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DashboardInferenceSettingOriginView(_SnapshotView):
    name: str
    scope: OwnerScopeKind | None
    origin: ContextRevision | None


class DashboardInferencePluginSnapshotView(_SnapshotView):
    name: PluginName
    binding: PluginBinding | None
    origin: ContextRevision


class DashboardInferenceSecretSnapshotView(_SnapshotView):
    name: SecretName
    revision: SecretRevision | None
    origin: ContextRevision


class DashboardInferencePermissionSnapshotView(_SnapshotView):
    origin: ContextRevision
    permissions: PermissionConfiguration


class DashboardInferenceConfigurationView(_SnapshotView):
    lineage: tuple[ContextRevision, ...]
    settings: ExecutionSettings
    setting_origins: tuple[DashboardInferenceSettingOriginView, ...]
    plugins: tuple[DashboardInferencePluginSnapshotView, ...]
    secrets: tuple[DashboardInferenceSecretSnapshotView, ...]
    permission_scopes: tuple[DashboardInferencePermissionSnapshotView, ...]

    @model_validator(mode="after")
    def complete_evidence(self) -> DashboardInferenceConfigurationView:
        if not self.lineage:
            raise ValueError("Run configuration requires its admitted lineage")
        if tuple(item.origin for item in self.permission_scopes) != self.lineage:
            raise ValueError(
                "Run permission snapshot must retain every lineage revision"
            )
        return self
