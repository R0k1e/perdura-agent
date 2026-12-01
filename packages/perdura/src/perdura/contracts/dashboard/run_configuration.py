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


class DashboardRunSettingOriginView(_SnapshotView):
    name: str
    scope: OwnerScopeKind | None
    origin: ContextRevision | None


class DashboardRunPluginSnapshotView(_SnapshotView):
    name: PluginName
    binding: PluginBinding | None
    origin: ContextRevision


class DashboardRunSecretSnapshotView(_SnapshotView):
    name: SecretName
    revision: SecretRevision | None
    origin: ContextRevision


class DashboardRunPermissionSnapshotView(_SnapshotView):
    origin: ContextRevision
    permissions: PermissionConfiguration


class DashboardRunConfigurationView(_SnapshotView):
    lineage: tuple[ContextRevision, ...]
    settings: ExecutionSettings
    setting_origins: tuple[DashboardRunSettingOriginView, ...]
    plugins: tuple[DashboardRunPluginSnapshotView, ...]
    secrets: tuple[DashboardRunSecretSnapshotView, ...]
    permission_scopes: tuple[DashboardRunPermissionSnapshotView, ...]

    @model_validator(mode="after")
    def complete_evidence(self) -> DashboardRunConfigurationView:
        if not self.lineage:
            raise ValueError("Run configuration requires its admitted lineage")
        if tuple(item.origin for item in self.permission_scopes) != self.lineage:
            raise ValueError(
                "Run permission snapshot must retain every lineage revision"
            )
        return self
