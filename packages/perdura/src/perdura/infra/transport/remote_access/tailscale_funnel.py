"""Typed adapter for the Tailscale Funnel CLI boundary."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from time import monotonic

import anyio
import httpx
from loguru import logger
from perdura.contracts.dashboard.backend import (
    FunnelMapping,
    RemoteAccessReason,
    RemoteAccessReasonKind,
)
from pydantic import BaseModel, ConfigDict, Field
from returns.result import Failure, Result, Success
from transitions import Machine

from .command import (
    TailscaleCommandRunner,
    extract_tailscale_authorization_url,
    run_tailscale_command,
)
from .contracts import TAILSCALE_FUNNEL_PORT

FunnelOriginProbe = Callable[[str], Awaitable[bool]]
_ORIGIN_READY_TIMEOUT_SECONDS = 60


class TailscaleFunnelTarget(BaseModel):
    model_config = ConfigDict(frozen=True)

    port: int = Field(ge=1, le=65535)

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class TailscaleFunnelStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    conflict: bool
    enabled: bool
    host: str | None = None
    conflicting_targets: tuple[str, ...] = ()
    public_conflict: bool = False

    @property
    def mapping(self) -> FunnelMapping:
        if self.enabled:
            return FunnelMapping.OPEN
        if self.public_conflict:
            return FunnelMapping.UNKNOWN
        return FunnelMapping.CLOSED

    @property
    def dashboard_url(self) -> str | None:
        if self.origin_url is None:
            return None
        return f"{self.origin_url}/dashboard/ui"

    @property
    def origin_url(self) -> str | None:
        if self.host is None:
            return None
        return f"https://{self.host}:{TAILSCALE_FUNNEL_PORT}"


class TailscaleFunnelState(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    remote_url: str | None = None
    authorization_url: str | None = None
    failure: RemoteAccessReason | None = None
    mapping: FunnelMapping = FunnelMapping.CLOSED


class TailscaleFunnelLifecycle:
    """Finite lifecycle for bounded Funnel observations and operator actions."""

    def __init__(self) -> None:
        self.state = "unavailable"
        self._machine = Machine(
            model=self,
            states=(
                "unavailable",
                "signed-out",
                "disabled",
                "approval-required",
                "opening",
                "enabled",
                "conflict",
                "failed",
            ),
            initial="unavailable",
            auto_transitions=False,
            transitions=[
                {"trigger": "mark_unavailable", "source": "*", "dest": "unavailable"},
                {"trigger": "mark_signed_out", "source": "*", "dest": "signed-out"},
                {"trigger": "mark_disabled", "source": "*", "dest": "disabled"},
                {
                    "trigger": "mark_approval_required",
                    "source": "*",
                    "dest": "approval-required",
                },
                {"trigger": "mark_enabled", "source": "*", "dest": "enabled"},
                {"trigger": "mark_opening", "source": "*", "dest": "opening"},
                {"trigger": "mark_conflict", "source": "*", "dest": "conflict"},
                {"trigger": "mark_failed", "source": "*", "dest": "failed"},
            ],
        )

    def mark(self, phase: str) -> None:
        triggers = {
            "unavailable": "mark_unavailable",
            "signed-out": "mark_signed_out",
            "disabled": "mark_disabled",
            "approval-required": "mark_approval_required",
            "enabled": "mark_enabled",
            "opening": "mark_opening",
            "conflict": "mark_conflict",
            "failed": "mark_failed",
        }
        trigger = triggers.get(phase)
        if trigger is None:
            raise ValueError(f"TailscaleFunnelLifecycle.mark: unknown phase={phase!r}")
        self._machine.dispatch(trigger)


def build_funnel_enable_argv(target: TailscaleFunnelTarget) -> tuple[str, ...]:
    return (
        "tailscale",
        "funnel",
        "--yes",
        "--bg",
        f"--https={TAILSCALE_FUNNEL_PORT}",
        target.local_url,
    )


def build_funnel_disable_argv(target: TailscaleFunnelTarget) -> tuple[str, ...]:
    return (
        "tailscale",
        "funnel",
        f"--https={TAILSCALE_FUNNEL_PORT}",
        target.local_url,
        "off",
    )


def _mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        entries = tuple(value.items())
        if all(isinstance(key, str) for key, _value in entries):
            return {key: item for key, item in entries if isinstance(key, str)}
    return None


def _proxies(value: object) -> tuple[str, ...]:
    current = _mapping(value)
    if current is None:
        return ()
    proxies: list[str] = []
    proxy = current.get("Proxy")
    if isinstance(proxy, str):
        proxies.append(proxy)
    for child in current.values():
        proxies.extend(_proxies(child))
    return tuple(proxies)


def _hostname(key: str) -> str | None:
    suffix = f":{TAILSCALE_FUNNEL_PORT}"
    if not key.endswith(suffix):
        return None
    host = key.removesuffix(suffix)
    if host and "." in host and not host.startswith(":"):
        return host
    return None


def parse_funnel_status(
    payload: Mapping[str, object],
    target: TailscaleFunnelTarget,
) -> TailscaleFunnelStatus:
    web = _mapping(payload.get("Web", {}))
    tcp = _mapping(payload.get("TCP", {}))
    allow = _mapping(payload.get("AllowFunnel", {}))
    if web is None or tcp is None or allow is None:
        raise ValueError("Invalid Tailscale Funnel configuration")
    if any(not isinstance(flag, bool) for flag in allow.values()):
        raise ValueError("Invalid Tailscale Funnel authorization")
    endpoints = {key: value for key, value in web.items() if _hostname(key) is not None}
    expected = target.local_url
    conflicting_targets = {
        proxy
        for value in endpoints.values()
        for proxy in _proxies(value)
        if proxy != expected
    }
    for key, value in endpoints.items():
        if not _proxies(value):
            conflicting_targets.add(f"{key}: {json.dumps(value, sort_keys=True)}")
    listener = _mapping(tcp.get(str(TAILSCALE_FUNNEL_PORT), {}))
    if listener is None:
        raise ValueError("Invalid Tailscale Funnel listener")
    forward = listener.get("TCPForward")
    if isinstance(forward, str):
        conflicting_targets.add(forward)
    own_host = next(
        (
            _hostname(key)
            for key, value in endpoints.items()
            if allow.get(key) is True and expected in _proxies(value)
        ),
        None,
    )
    if conflicting_targets:
        return TailscaleFunnelStatus(
            conflict=True,
            enabled=own_host is not None,
            conflicting_targets=tuple(sorted(conflicting_targets)),
            public_conflict=any(
                flag and _hostname(key) is not None for key, flag in allow.items()
            ),
        )
    if own_host is not None:
        return TailscaleFunnelStatus(conflict=False, enabled=True, host=own_host)
    return TailscaleFunnelStatus(conflict=False, enabled=False)


async def probe_funnel_origin(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=2.0, follow_redirects=True) as client:
            response = await client.get(url)
    except httpx.HTTPError:
        return False
    return response.is_success


def _status_unavailable(stderr: str) -> RemoteAccessReason:
    return RemoteAccessReason(
        kind=RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE,
        detail=stderr.strip() or None,
    )


class TailscaleFunnelController:
    """Owns one exact HTTPS Funnel mapping without mirroring Tailscale state."""

    def __init__(
        self,
        *,
        target: TailscaleFunnelTarget,
        command_runner: TailscaleCommandRunner = run_tailscale_command,
        origin_probe: FunnelOriginProbe = probe_funnel_origin,
    ) -> None:
        self._target = target
        self._command_runner = command_runner
        self._origin_probe = origin_probe
        self._state = TailscaleFunnelState()
        self._lifecycle = TailscaleFunnelLifecycle()
        self._observation_lock = anyio.Lock()
        self._origin_wait_started: float | None = None

    @property
    def local_url(self) -> str:
        return self._target.local_url

    def state(self) -> TailscaleFunnelState:
        return self._state

    def _authorization_url_from_output(self, stdout: str, stderr: str) -> str | None:
        return extract_tailscale_authorization_url(f"{stdout}\n{stderr}")

    async def _record_command_failure(
        self,
        *,
        returncode: int,
        stdout: str,
        stderr: str,
    ) -> TailscaleFunnelState:
        observation = await self._read_status()
        mapping = (
            observation.unwrap().mapping
            if isinstance(observation, Success)
            else FunnelMapping.UNKNOWN
        )
        authorization_url = self._authorization_url_from_output(stdout, stderr)
        if authorization_url is not None:
            self._lifecycle.mark("approval-required")
            self._state = TailscaleFunnelState(
                mapping=mapping, authorization_url=authorization_url
            )
            return self._state
        self._lifecycle.mark("failed")
        logger.warning(
            "perdura.infra.transport.remote_access.tailscale_funnel."
            "TailscaleFunnelController: funnel command failed; "
            f"target={self._target.local_url!r} returncode={returncode} "
            f"stdout={stdout!r} stderr={stderr!r}"
        )
        self._state = TailscaleFunnelState(
            mapping=mapping,
            failure=RemoteAccessReason(
                kind=RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
                detail=stderr.strip() or None,
            ),
        )
        return self._state

    async def refresh(self) -> TailscaleFunnelState:
        async with self._observation_lock:
            return await self._refresh()

    async def _read_status(self) -> Result[TailscaleFunnelStatus, RemoteAccessReason]:
        returncode, stdout, stderr = await self._command_runner(
            ("tailscale", "funnel", "status", "--json")
        )
        if returncode != 0:
            return Failure(_status_unavailable(stderr))
        try:
            payload = json.loads(stdout)
            if not isinstance(payload, Mapping):
                raise ValueError
            return Success(parse_funnel_status(payload, self._target))
        except ValueError as exc:
            return Failure(
                RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED,
                    detail=str(exc) or None,
                )
            )

    def _unconfirmed(self, failure: RemoteAccessReason) -> TailscaleFunnelState:
        self._lifecycle.mark(
            "failed"
            if failure.kind is RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED
            else "unavailable"
        )
        self._state = TailscaleFunnelState(
            mapping=FunnelMapping.UNKNOWN,
            authorization_url=self._state.authorization_url,
            failure=failure,
        )
        return self._state

    async def _refresh(self) -> TailscaleFunnelState:
        observation = await self._read_status()
        if isinstance(observation, Failure):
            return self._unconfirmed(observation.failure())
        status = observation.unwrap()
        if status.conflict:
            self._lifecycle.mark("conflict")
            self._state = TailscaleFunnelState(
                mapping=status.mapping,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT,
                    detail=(
                        f"HTTPS port {TAILSCALE_FUNNEL_PORT}: "
                        + ", ".join(status.conflicting_targets)
                    ),
                ),
            )
            return self._state
        if not status.enabled or status.origin_url is None:
            self._origin_wait_started = None
            self._state = TailscaleFunnelState(
                mapping=status.mapping,
                authorization_url=self._state.authorization_url,
            )
            self._lifecycle.mark("disabled")
            return self._state
        if self._state.enabled and self._state.remote_url == status.dashboard_url:
            return self._state
        # Admit the configured authority so its own HTTPS readiness request can
        # reach the Host. QR publication still requires a successful probe.
        self._state = TailscaleFunnelState(
            mapping=status.mapping, remote_url=status.dashboard_url
        )
        if self._origin_wait_started is None:
            self._origin_wait_started = monotonic()
        if not await self._origin_probe(status.origin_url):
            timed_out = (
                monotonic() - self._origin_wait_started >= _ORIGIN_READY_TIMEOUT_SECONDS
            )
            self._lifecycle.mark("failed" if timed_out else "opening")
            self._state = TailscaleFunnelState(
                mapping=status.mapping,
                remote_url=status.dashboard_url,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT
                    if timed_out
                    else RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY
                ),
            )
            return self._state
        self._state = TailscaleFunnelState(
            mapping=status.mapping,
            enabled=True,
            remote_url=status.dashboard_url,
        )
        self._lifecycle.mark("enabled")
        self._origin_wait_started = None
        return self._state

    async def enable(self) -> TailscaleFunnelState:
        async with self._observation_lock:
            self._origin_wait_started = None
            self._state = TailscaleFunnelState(
                mapping=self._state.mapping,
                authorization_url=self._state.authorization_url,
            )
            return await self._enable()

    async def _enable(self) -> TailscaleFunnelState:
        current = await self._refresh()
        if self._lifecycle.state == "conflict":
            return current
        if current.failure is not None and current.failure.kind not in {
            RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY,
            RemoteAccessReasonKind.FUNNEL_ORIGIN_TIMEOUT,
            RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
        }:
            return current
        if current.enabled:
            return current
        returncode, stdout, stderr = await self._command_runner(
            build_funnel_enable_argv(self._target)
        )
        if returncode != 0:
            return await self._record_command_failure(
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )
        return await self._refresh()

    async def disable(self) -> TailscaleFunnelState:
        # The request ends when its page closes; access must still be closed.
        with anyio.CancelScope(shield=True):
            async with self._observation_lock:
                return await self._disable()

    async def _disable(self) -> TailscaleFunnelState:
        current = await self._refresh()
        if (
            self._lifecycle.state == "conflict"
            and current.mapping != FunnelMapping.OPEN
        ):
            return current
        # The daemon observation can be unknown even when Funnel reports an empty map.
        # An explicit close still targets only this Host's mapping.
        returncode, _, stderr = await self._command_runner(
            build_funnel_disable_argv(self._target)
        )
        if returncode != 0:
            return self._unconfirmed(_status_unavailable(stderr))
        self._state = TailscaleFunnelState()
        return await self._refresh()
