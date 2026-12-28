from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated

from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
)
from perdura.contracts.update_surface import ProductSurfaceKind
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from pydantic import AfterValidator, BaseModel, ConfigDict, Field


class DashboardRemoteAccessAction(StrEnum):
    SETUP = "setup"
    LOGIN = "login"
    ENABLE = "enable"
    DISABLE = "disable"


class DashboardRemoteAccessPhase(StrEnum):
    UNAVAILABLE = "unavailable"
    SIGNED_OUT = "signed-out"
    DISABLED = "disabled"
    APPROVAL_REQUIRED = "approval-required"
    OPENING = "opening"
    ENABLED = "enabled"
    CONFLICT = "conflict"
    FAILED = "failed"


class RemoteLoginPhase(StrEnum):
    """Where the host's own access-client session stands.

    UNAVAILABLE means the daemon is down or its status could not be read.
    The reason distinguishes a stopped daemon from uncertain access.
    """

    UNAVAILABLE = "unavailable"
    IDLE = "idle"
    WAITING = "waiting"
    READY = "ready"
    FAILED = "failed"


class RemoteAccessReasonKind(StrEnum):
    CLIENT_NOT_INSTALLED = "client-not-installed"
    DAEMON_NOT_RUNNING = "daemon-not-running"
    DEVICE_NOT_SIGNED_IN = "device-not-signed-in"
    DAEMON_READY = "daemon-ready"
    FUNNEL_AUTHORIZATION_REQUIRED = "funnel-authorization-required"
    DEVICE_AUTHORIZATION_REQUIRED = "device-authorization-required"
    LOGIN_START_FAILED = "login-start-failed"
    LOGIN_FAILED = "login-failed"
    FUNNEL_PORT_CONFLICT = "funnel-port-conflict"
    FUNNEL_STATUS_UNAVAILABLE = "funnel-status-unavailable"
    FUNNEL_STATUS_MALFORMED = "funnel-status-malformed"
    FUNNEL_COMMAND_FAILED = "funnel-command-failed"
    FUNNEL_ORIGIN_NOT_READY = "funnel-origin-not-ready"
    FUNNEL_ORIGIN_TIMEOUT = "funnel-origin-timeout"
    FUNNEL_CLOSING_UNCONFIRMED = "funnel-closing-unconfirmed"


class RemoteAccessReason(BaseModel):
    """Why remote access sits in its current phase.

    ``kind`` is the enumerable conclusion every surface renders in its own
    language. ``detail`` is machine-produced evidence, so it is carried and
    displayed as the external tool emitted it, but for the credentials in it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: RemoteAccessReasonKind
    detail: Annotated[str, AfterValidator(sanitize_diagnostic_text)] | None = None


class RemoteAccessDiagnostic(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: RemoteAccessReason
    guide: tuple[str, ...]


_REMOTE_ACCESS_GUIDES: Mapping[RemoteAccessReasonKind, tuple[str, ...]] = {
    RemoteAccessReasonKind.CLIENT_NOT_INSTALLED: ("perdura remote-access setup",),
    RemoteAccessReasonKind.DAEMON_NOT_RUNNING: ("perdura remote-access setup",),
    RemoteAccessReasonKind.DEVICE_NOT_SIGNED_IN: ("perdura remote-access login",),
    RemoteAccessReasonKind.DAEMON_READY: (),
    RemoteAccessReasonKind.FUNNEL_AUTHORIZATION_REQUIRED: (),
    RemoteAccessReasonKind.DEVICE_AUTHORIZATION_REQUIRED: (),
    RemoteAccessReasonKind.LOGIN_START_FAILED: (),
    RemoteAccessReasonKind.LOGIN_FAILED: (),
    RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT: (),
    RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE: (),
    RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED: (),
    RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED: (),
    RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY: (),
    RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT: (),
    RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED: (),
}


def remote_access_diagnostic(reason: RemoteAccessReason) -> RemoteAccessDiagnostic:
    """Pair a reason with the next step that resolves that exact reason.

    The guide is a function of the reason being reported, so a surface can
    never show one observation's conclusion beside another observation's
    command. An empty tuple is the single representation of "this reason has no
    command to give"; those reasons resolve through a link or through the
    surface's own control.
    """

    return RemoteAccessDiagnostic(
        reason=reason,
        guide=_REMOTE_ACCESS_GUIDES[reason.kind],
    )


def remote_access_prerequisite_reason(
    *,
    client_installed: bool,
    login_phase: RemoteLoginPhase,
    login_failure: RemoteAccessReason | None,
) -> RemoteAccessReason | None:
    """The earliest prerequisite of remote access that is not met, if any.

    Returned in causal order — a client that is not installed cannot have a
    daemon — and None when both hold, which is the only state in which a Funnel
    observation means anything.
    """

    if not client_installed:
        return RemoteAccessReason(kind=RemoteAccessReasonKind.CLIENT_NOT_INSTALLED)
    if login_phase is not RemoteLoginPhase.UNAVAILABLE:
        return None
    if login_failure is not None:
        return login_failure
    return RemoteAccessReason(kind=RemoteAccessReasonKind.DAEMON_NOT_RUNNING)


class DashboardPairingQrView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    display_code: str
    dashboard_url: str


class DashboardPendingDeviceView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str
    created_at: str
    last_seen_at: str
    pairing_id: str
    display_code: str
    user_agent: str
    source_address: str
    expires_in_seconds: float


class DashboardConnectedDeviceView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    device_id: str
    label: str
    created_at: str
    last_seen_at: str


class DashboardDeviceRenameRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    label: str = Field(min_length=1, max_length=120)


class FunnelMapping(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    UNKNOWN = "unknown"


class BackendAccessView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    local_url: str
    remote_url: str | None
    authorization_url: str | None
    phase: DashboardRemoteAccessPhase
    mapping: FunnelMapping
    reason: RemoteAccessReason
    guide: tuple[str, ...]
    primary_action: DashboardRemoteAccessAction | None = None
    host_login_name: str | None = None
    pairing: DashboardPairingQrView | None = None
    can_manage_devices: bool = False
    devices: tuple[DashboardConnectedDeviceView, ...] = ()
    paired_device: DashboardConnectedDeviceView | None = None


class BackendSectionView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    surface_kind: ProductSurfaceKind
    access: BackendAccessView
    diagnostics: DashboardRuntimeDiagnosticsView
    account_usage: DashboardRuntimeAccountUsageView


__all__ = [
    "BackendAccessView",
    "BackendSectionView",
    "DashboardConnectedDeviceView",
    "DashboardDeviceRenameRequest",
    "DashboardPairingQrView",
    "DashboardPendingDeviceView",
    "DashboardRemoteAccessAction",
    "DashboardRemoteAccessPhase",
    "FunnelMapping",
    "RemoteAccessDiagnostic",
    "RemoteAccessReason",
    "RemoteAccessReasonKind",
    "RemoteLoginPhase",
    "remote_access_diagnostic",
    "remote_access_prerequisite_reason",
]
