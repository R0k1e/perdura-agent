from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import anyio
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    MutationCallContext,
    NotFoundBoundaryError,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.contracts.dashboard.backend import (
    BackendAccessView,
    BackendSectionView,
    DashboardConnectedDeviceView,
    DashboardPairingQrView,
    DashboardPendingDeviceView,
    DashboardRemoteAccessAction,
    DashboardRemoteAccessPhase,
    FunnelMapping,
    RemoteAccessReason,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
    remote_access_diagnostic,
    remote_access_prerequisite_reason,
)
from perdura.contracts.dashboard.instance_diagnostics import (
    DashboardRuntimeAccountUsageView,
    DashboardRuntimeDiagnosticsView,
)
from perdura.contracts.update_surface import ProductSurfaceKind
from returns.result import Failure, Result, Success


class BackendServeState(Protocol):
    @property
    def enabled(self) -> bool: ...

    @property
    def remote_url(self) -> str | None: ...

    @property
    def authorization_url(self) -> str | None: ...

    @property
    def failure(self) -> RemoteAccessReason | None: ...

    @property
    def has_history(self) -> bool: ...

    @property
    def mapping(self) -> FunnelMapping: ...


class BackendRemoteListener(Protocol):
    def state(self) -> BackendServeState: ...

    async def refresh(self) -> BackendServeState: ...

    def want_open(self) -> None: ...

    async def enable(self) -> BackendServeState: ...

    async def disable(self) -> BackendServeState: ...


class BackendLoginState(Protocol):
    @property
    def phase(self) -> RemoteLoginPhase: ...

    @property
    def login_url(self) -> str | None: ...

    @property
    def failure(self) -> RemoteAccessReason | None: ...

    @property
    def login_name(self) -> str | None: ...

    @property
    def enable_failure(self) -> RemoteAccessReason | None: ...


class BackendRemoteLogin(Protocol):
    def state(self) -> BackendLoginState: ...

    async def refresh(self) -> BackendLoginState: ...

    async def start_login(self, *, open_on_ready: bool = False) -> object: ...

    async def withdraw_open_wish(self) -> None: ...


class BackendPendingAdmission(Protocol):
    @property
    def label(self) -> str: ...

    @property
    def created_at(self) -> str: ...

    @property
    def last_seen_at(self) -> str: ...

    @property
    def expires_in_seconds(self) -> float: ...

    @property
    def pairing_id(self) -> str: ...

    @property
    def display_code(self) -> str: ...

    @property
    def user_agent(self) -> str: ...

    @property
    def source_address(self) -> str: ...


class BackendConnectedDevice(Protocol):
    @property
    def last_seen_at(self) -> str: ...

    @property
    def device_id(self) -> str: ...

    @property
    def label(self) -> str: ...

    @property
    def created_at(self) -> str: ...


class BackendPairingPort(Protocol):
    def dashboard_device(self, candidate: str) -> BackendConnectedDevice | None: ...

    def current_pairing(self) -> tuple[str, str] | None: ...

    def issue_pairing_code(self) -> tuple[str, str]: ...

    def pending_admissions(self) -> tuple[BackendPendingAdmission, ...]: ...

    def list_devices(self) -> tuple[BackendConnectedDevice, ...]: ...

    def allow_pairing(self, pairing_id: str) -> BackendConnectedDevice | None: ...

    def deny_pairing(self, pairing_id: str) -> bool: ...

    def revoke_device(self, device_id: str) -> bool: ...

    def rename_device(self, device_id: str, label: str) -> bool: ...


class BackendServerState(Protocol):
    """Host server state members consumed by the backend surface."""

    @property
    def remote_listener(self) -> BackendRemoteListener: ...

    @property
    def remote_login(self) -> BackendRemoteLogin: ...


# Installing Tailscale is not something this host can do for the operator, so
# an absent client projects no action; a stopped daemon is exactly what the
# Setup action starts.
_PREREQUISITES: Mapping[
    RemoteAccessReasonKind, tuple[DashboardRemoteAccessAction | None, FunnelMapping]
] = {
    RemoteAccessReasonKind.CLIENT_NOT_INSTALLED: (None, FunnelMapping.CLOSED),
    RemoteAccessReasonKind.DAEMON_NOT_RUNNING: (
        DashboardRemoteAccessAction.SETUP,
        FunnelMapping.CLOSED,
    ),
    RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE: (
        DashboardRemoteAccessAction.DISABLE,
        FunnelMapping.UNKNOWN,
    ),
    RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED: (
        DashboardRemoteAccessAction.DISABLE,
        FunnelMapping.UNKNOWN,
    ),
}


class _JoinedCheck:
    """One check at a time, and its end is the answer of all who came meanwhile.

    A request that leaves ends its check unfinished; one that waited runs the next.
    """

    def __init__(self) -> None:
        self._running: anyio.Event | None = None
        self._finished: anyio.Event | None = None

    async def run(self, check: Callable[[], Awaitable[None]]) -> None:
        while (running := self._running) is not None:
            await running.wait()
            if self._finished is running:
                return
        self._running = ended = anyio.Event()
        try:
            await check()
            self._finished = ended
        finally:
            self._running = None
            ended.set()


@dataclass(frozen=True)
class BackendSurfaceService:
    server_state: BackendServerState
    client_installed: Callable[[], bool]
    setup_remote_access_action: Callable[[], Awaitable[None]]
    diagnostics_reader: Callable[[], DashboardRuntimeDiagnosticsView]
    account_usage_reader: Callable[[], Awaitable[DashboardRuntimeAccountUsageView]]
    pairing: BackendPairingPort | None = None
    _page_check: _JoinedCheck = field(default_factory=_JoinedCheck, init=False)

    async def dashboard_pending_pairing(
        self, context: BoundaryCallContext, *, on_loopback: bool
    ) -> Result[tuple[DashboardPendingDeviceView, ...], BoundaryError]:
        async def operation() -> tuple[DashboardPendingDeviceView, ...]:
            pairing = self._pairing_port()
            if (
                not on_loopback
                or context.principal_id != "local:operator"
                or pairing is None
            ):
                return ()
            return tuple(
                DashboardPendingDeviceView(
                    label=item.label,
                    created_at=item.created_at,
                    last_seen_at=item.last_seen_at,
                    pairing_id=item.pairing_id,
                    display_code=item.display_code,
                    user_agent=item.user_agent,
                    source_address=item.source_address,
                    expires_in_seconds=item.expires_in_seconds,
                )
                for item in pairing.pending_admissions()
            )

        return await boundary_result(operation)

    async def dashboard_section(
        self,
        context: BoundaryCallContext,
        *,
        local_url: str,
        surface_kind: ProductSurfaceKind,
        on_loopback: bool = True,
        dashboard_session: str | None = None,
    ) -> Result[BackendSectionView, BoundaryError]:
        actions_allowed = on_loopback and context.principal_id == "local:operator"

        async def operation() -> BackendSectionView:
            section = await self.refresh_section(
                actions_allowed=actions_allowed,
                local_url=local_url,
                surface_kind=surface_kind,
                on_loopback=on_loopback,
            )
            pairing = self._pairing_port()
            device = (
                pairing.dashboard_device(dashboard_session)
                if not on_loopback
                and pairing is not None
                and dashboard_session is not None
                else None
            )
            if device is None:
                return section
            return section.model_copy(
                update={
                    "access": section.access.model_copy(
                        update={
                            "paired_device": DashboardConnectedDeviceView(
                                device_id=device.device_id,
                                label=device.label,
                                created_at=device.created_at,
                                last_seen_at=device.last_seen_at,
                            ),
                        }
                    )
                }
            )

        return await boundary_result(operation)

    async def dashboard_setup_remote_access(
        self,
        context: MutationCallContext,
        *,
        local_url: str,
    ) -> Result[BackendAccessView, BoundaryError]:
        del context
        return await boundary_result(
            lambda: self.setup_remote_access(local_url=local_url)
        )

    async def dashboard_start_login(
        self,
        context: MutationCallContext,
        *,
        local_url: str,
    ) -> Result[BackendAccessView, BoundaryError]:
        del context
        return await boundary_result(
            lambda: self.start_remote_access_login(local_url=local_url)
        )

    async def dashboard_enable_remote_access(
        self,
        context: MutationCallContext,
        *,
        local_url: str,
    ) -> Result[BackendAccessView, BoundaryError]:
        del context
        return await boundary_result(
            lambda: self.enable_remote_access(local_url=local_url)
        )

    async def dashboard_disable_remote_access(
        self,
        context: MutationCallContext,
        *,
        local_url: str,
    ) -> Result[BackendAccessView, BoundaryError]:
        del context
        return await boundary_result(
            lambda: self.disable_remote_access(local_url=local_url)
        )

    async def dashboard_allow_pairing(
        self,
        context: MutationCallContext,
        *,
        pairing_id: str,
    ) -> Result[None, BoundaryError]:
        del context

        async def operation() -> Result[None, BoundaryError]:
            pairing_port = self._pairing_port()
            if pairing_port is None or pairing_port.allow_pairing(pairing_id) is None:
                return Failure(
                    NotFoundBoundaryError(
                        problem=BoundaryProblem(
                            message="The pairing request is not pending."
                        )
                    )
                )
            return Success(None)

        return await boundary_result_passthrough(operation)

    async def dashboard_deny_pairing(
        self,
        context: MutationCallContext,
        *,
        pairing_id: str,
    ) -> Result[None, BoundaryError]:
        del context

        async def operation() -> Result[None, BoundaryError]:
            pairing_port = self._pairing_port()
            if pairing_port is None or not pairing_port.deny_pairing(pairing_id):
                return Failure(
                    NotFoundBoundaryError(
                        problem=BoundaryProblem(
                            message="The pairing request is not pending."
                        )
                    )
                )
            return Success(None)

        return await boundary_result_passthrough(operation)

    async def dashboard_rename_device(
        self,
        context: MutationCallContext,
        *,
        local_url: str,
        device_id: str,
        label: str,
    ) -> Result[BackendAccessView, BoundaryError]:
        del context

        async def operation() -> Result[BackendAccessView, BoundaryError]:
            pairing_port = self._pairing_port()
            if pairing_port is None or not pairing_port.rename_device(device_id, label):
                return Failure(
                    NotFoundBoundaryError(
                        problem=BoundaryProblem(message="The device is not admitted.")
                    )
                )
            return Success(
                await self.refresh_access_view(
                    actions_allowed=True, local_url=local_url
                )
            )

        return await boundary_result_passthrough(operation)

    async def dashboard_revoke_device(
        self,
        context: MutationCallContext,
        *,
        local_url: str,
        device_id: str,
    ) -> Result[BackendAccessView, BoundaryError]:
        del context

        async def operation() -> Result[BackendAccessView, BoundaryError]:
            pairing_port = self._pairing_port()
            if pairing_port is None or not pairing_port.revoke_device(device_id):
                return Failure(
                    NotFoundBoundaryError(
                        problem=BoundaryProblem(message="The device is not admitted.")
                    )
                )
            return Success(
                await self.refresh_access_view(
                    actions_allowed=True, local_url=local_url
                )
            )

        return await boundary_result_passthrough(operation)

    def _dead_end_view(
        self,
        *,
        actions_allowed: bool,
        local_url: str,
        phase: DashboardRemoteAccessPhase,
        reason: RemoteAccessReason,
        mapping: FunnelMapping,
        primary_action: DashboardRemoteAccessAction | None,
    ) -> BackendAccessView:
        """Report what stands in the way, and nothing that depends on it.

        A remembered Funnel URL, authorization link, or account belongs to an
        observation whose precondition has since failed, so none of them is
        projected here.
        """

        return BackendAccessView(
            local_url=local_url,
            remote_url=None,
            authorization_url=None,
            phase=phase,
            mapping=mapping,
            reason=reason,
            guide=remote_access_diagnostic(reason).guide,
            primary_action=primary_action if actions_allowed else None,
            host_login_name=None,
            can_manage_devices=actions_allowed,
            devices=self._device_projection(),
        )

    def _pairing_port(self) -> BackendPairingPort | None:
        if self.pairing is not None:
            return self.pairing
        return getattr(self.server_state, "pairing", None)

    def _device_projection(self) -> tuple[DashboardConnectedDeviceView, ...]:
        pairing_port = self._pairing_port()
        if pairing_port is None:
            return ()
        return tuple(
            DashboardConnectedDeviceView(
                device_id=item.device_id,
                label=item.label,
                created_at=item.created_at,
                last_seen_at=item.last_seen_at,
            )
            for item in pairing_port.list_devices()
        )

    def _pairing_projection(
        self,
        *,
        on_loopback: bool,
        enabled: bool,
        remote_url: str | None,
    ) -> DashboardPairingQrView | None:
        pairing_port = self._pairing_port()
        if not on_loopback or pairing_port is None:
            return None
        current = pairing_port.current_pairing()
        if enabled and remote_url is not None and current is None:
            current = pairing_port.issue_pairing_code()
        pairing = None
        if enabled and current is not None and remote_url is not None:
            code, display = current
            pairing = DashboardPairingQrView(
                display_code=display,
                dashboard_url=f"{remote_url}#code={code}",
            )
        return pairing

    def read_access_view(
        self,
        *,
        actions_allowed: bool,
        local_url: str,
        on_loopback: bool = True,
    ) -> BackendAccessView:
        """Project the earliest unmet prerequisite, then the Funnel observation.

        The guards run in the causal order of the prerequisites, so a Funnel
        conclusion is never reported while the daemon that would have produced
        it is known not to be answering.
        """

        login_state = self.server_state.remote_login.state()
        listener_state = self.server_state.remote_listener.state()
        listener_failure = listener_state.failure
        unmet_prerequisite = remote_access_prerequisite_reason(
            client_installed=self.client_installed(),
            login_phase=login_state.phase,
            login_failure=login_state.failure,
        )
        if unmet_prerequisite is not None:
            action, mapping = _PREREQUISITES[unmet_prerequisite.kind]
            return self._dead_end_view(
                actions_allowed=actions_allowed,
                local_url=local_url,
                phase=DashboardRemoteAccessPhase.FAILED
                if action is DashboardRemoteAccessAction.DISABLE
                else DashboardRemoteAccessPhase.UNAVAILABLE,
                mapping=mapping,
                reason=unmet_prerequisite,
                primary_action=action,
            )
        if (
            listener_failure is None
            and not listener_state.enabled
            and listener_state.authorization_url is None
            and login_state.phase is RemoteLoginPhase.READY
        ):
            listener_failure = login_state.enable_failure
        login_failure = login_state.failure
        remote_url = listener_state.remote_url
        authorization_url = login_state.login_url or listener_state.authorization_url
        phase = DashboardRemoteAccessPhase.SIGNED_OUT
        primary_action: DashboardRemoteAccessAction | None = (
            DashboardRemoteAccessAction.LOGIN
        )
        # A reachable daemon on a host nobody has signed in to is not "ready":
        # the default reason names the sign-in that is actually missing, and
        # every branch below that requires a session overrides it.
        reason = RemoteAccessReason(kind=RemoteAccessReasonKind.DEVICE_NOT_SIGNED_IN)
        mapping = listener_state.mapping
        if (
            login_state.phase is RemoteLoginPhase.IDLE
            and not listener_state.has_history
            and listener_failure is not None
            and listener_failure.kind
            in (
                RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE,
                RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED,
            )
        ):
            # A signed-out client with no history has no public address to check.
            listener_failure = None
            mapping = FunnelMapping.CLOSED
        if listener_failure is not None:
            phase = (
                DashboardRemoteAccessPhase.CONFLICT
                if listener_failure.kind is RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT
                else DashboardRemoteAccessPhase.OPENING
                if listener_failure.kind
                is RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY
                else DashboardRemoteAccessPhase.FAILED
            )
            reason = listener_failure
            primary_action = (
                DashboardRemoteAccessAction.ENABLE
                if reason.kind
                in (
                    RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
                    RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT,
                )
                else DashboardRemoteAccessAction.DISABLE
                if phase is not DashboardRemoteAccessPhase.CONFLICT
                or mapping == FunnelMapping.OPEN
                else None
            )
        elif listener_state.enabled:
            phase = DashboardRemoteAccessPhase.ENABLED
            reason = RemoteAccessReason(kind=RemoteAccessReasonKind.DAEMON_READY)
            primary_action = DashboardRemoteAccessAction.DISABLE
        elif listener_state.authorization_url is not None:
            phase = DashboardRemoteAccessPhase.APPROVAL_REQUIRED
            reason = RemoteAccessReason(
                kind=RemoteAccessReasonKind.FUNNEL_AUTHORIZATION_REQUIRED
            )
            primary_action = DashboardRemoteAccessAction.ENABLE
        elif login_state.phase is RemoteLoginPhase.IDLE:
            remote_url = authorization_url = None
        elif login_state.phase is RemoteLoginPhase.WAITING:
            phase = DashboardRemoteAccessPhase.APPROVAL_REQUIRED
            reason = RemoteAccessReason(
                kind=RemoteAccessReasonKind.DEVICE_AUTHORIZATION_REQUIRED
            )
            primary_action = None
        elif login_state.phase is RemoteLoginPhase.FAILED:
            phase = DashboardRemoteAccessPhase.FAILED
            reason = (
                login_failure
                if login_failure is not None
                else RemoteAccessReason(kind=RemoteAccessReasonKind.LOGIN_FAILED)
            )
            primary_action = DashboardRemoteAccessAction.LOGIN
        elif login_state.phase is RemoteLoginPhase.READY:
            phase = DashboardRemoteAccessPhase.DISABLED
            reason = RemoteAccessReason(kind=RemoteAccessReasonKind.DAEMON_READY)
            primary_action = DashboardRemoteAccessAction.ENABLE
        pairing = self._pairing_projection(
            on_loopback=on_loopback and actions_allowed,
            enabled=phase is DashboardRemoteAccessPhase.ENABLED,
            remote_url=remote_url,
        )
        return BackendAccessView(
            local_url=local_url,
            remote_url=remote_url,
            authorization_url=authorization_url if actions_allowed else None,
            phase=phase,
            mapping=mapping,
            reason=reason,
            guide=remote_access_diagnostic(reason).guide,
            primary_action=primary_action if actions_allowed else None,
            host_login_name=login_state.login_name,
            pairing=pairing,
            can_manage_devices=actions_allowed,
            devices=self._device_projection(),
        )

    async def setup_remote_access(
        self,
        *,
        local_url: str,
    ) -> BackendAccessView:
        self.server_state.remote_listener.want_open()
        await self.setup_remote_access_action()
        await self.server_state.remote_login.start_login(open_on_ready=True)
        return await self.refresh_access_view(
            actions_allowed=True,
            local_url=local_url,
        )

    async def start_remote_access_login(
        self,
        *,
        local_url: str,
    ) -> BackendAccessView:
        self.server_state.remote_listener.want_open()
        await self.server_state.remote_login.start_login(open_on_ready=True)
        return await self.refresh_access_view(
            actions_allowed=True,
            local_url=local_url,
        )

    async def enable_remote_access(
        self,
        *,
        local_url: str,
    ) -> BackendAccessView:
        await self.server_state.remote_login.withdraw_open_wish()
        listener_state = await self.server_state.remote_listener.enable()
        if (
            listener_state.failure is not None
            or listener_state.authorization_url is not None
        ):
            # The Funnel observation this action just produced must be reported
            # against a current prerequisite, not a remembered one, and must
            # not be overwritten by a second Funnel read.
            await self.server_state.remote_login.refresh()
            return self.read_access_view(actions_allowed=True, local_url=local_url)
        pairing_port = self._pairing_port()
        if pairing_port is not None and listener_state.enabled:
            pairing_port.issue_pairing_code()
        return await self.refresh_access_view(
            actions_allowed=True,
            local_url=local_url,
        )

    async def disable_remote_access(
        self,
        *,
        local_url: str,
    ) -> BackendAccessView:
        await self.server_state.remote_login.withdraw_open_wish()
        listener_state = await self.server_state.remote_listener.disable()
        if listener_state.failure is not None:
            await self.server_state.remote_login.refresh()
            return self.read_access_view(actions_allowed=True, local_url=local_url)
        return await self.refresh_access_view(
            actions_allowed=True,
            local_url=local_url,
        )

    async def refresh_access_view(
        self,
        *,
        actions_allowed: bool,
        local_url: str,
    ) -> BackendAccessView:
        """Re-take both observations, so neither conclusion can be stale.

        The Funnel read is not skipped when the daemon is unreachable: skipping
        it is what let one failed startup observation outlive the condition
        that produced it, and what let a remembered Funnel URL stay an admitted
        transport authority. An unreachable daemon makes the read fail at once
        rather than wait.
        """

        await self._check_access()
        return self.read_access_view(
            actions_allowed=actions_allowed, local_url=local_url
        )

    async def _check_access(self) -> None:
        await self.server_state.remote_login.refresh()
        await self.server_state.remote_listener.refresh()
        if self.server_state.remote_listener.state().enabled:
            await self.server_state.remote_login.withdraw_open_wish()

    async def issue_pairing_code(
        self,
        *,
        local_url: str,
    ) -> BackendAccessView:
        pairing_port = self._pairing_port()
        if pairing_port is not None:
            pairing_port.issue_pairing_code()
        return await self.refresh_access_view(
            actions_allowed=True,
            local_url=local_url,
        )

    async def read_account_usage_view(self) -> DashboardRuntimeAccountUsageView:
        return await self.account_usage_reader()

    async def refresh_section(
        self,
        *,
        actions_allowed: bool,
        local_url: str,
        surface_kind: ProductSurfaceKind,
        on_loopback: bool = True,
    ) -> BackendSectionView:
        await self._page_check.run(self._check_access)
        access = self.read_access_view(
            actions_allowed=actions_allowed,
            local_url=local_url,
            on_loopback=on_loopback,
        )
        return BackendSectionView(
            surface_kind=surface_kind,
            access=access,
            diagnostics=self.diagnostics_reader(),
            account_usage=await self.read_account_usage_view(),
        )


def build_backend_surface_service(
    *,
    server_state: BackendServerState,
    client_installed_reader: Callable[[], bool],
    setup_remote_access_action: Callable[[], Awaitable[None]],
    diagnostics_reader: Callable[[], DashboardRuntimeDiagnosticsView],
    account_usage_reader: Callable[[], Awaitable[DashboardRuntimeAccountUsageView]],
) -> BackendSurfaceService:
    return BackendSurfaceService(
        server_state=server_state,
        client_installed=client_installed_reader,
        setup_remote_access_action=setup_remote_access_action,
        diagnostics_reader=diagnostics_reader,
        account_usage_reader=account_usage_reader,
    )


__all__ = [
    "BackendSurfaceService",
    "build_backend_surface_service",
]
