"""Typed adapter for the Tailscale Funnel CLI boundary."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from time import monotonic

import anyio
import httpx
from loguru import logger
from perdura.contracts.dashboard.backend import (
    FunnelMapping,
    RemoteAccessReason,
    RemoteAccessReasonKind,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.primitive.durable_io import PublicationMode, write_bytes
from pydantic import BaseModel, ConfigDict, Field
from transitions import Machine

from .command import (
    TailscaleCommandRunner,
    extract_tailscale_authorization_url,
    run_owned_tailscale_command,
    run_tailscale_command,
)
from .contracts import TAILSCALE_FUNNEL_PORT

FunnelOriginProbe = Callable[[str], Awaitable[bool]]
_ORIGIN_READY_TIMEOUT_SECONDS = 60
_CLOSING_FIRST_RETRY_SECONDS = 1.0
_CLOSING_LAST_RETRY_SECONDS = 60.0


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
    has_history: bool = False


class RemoteAccessRecord(BaseModel):
    """What one Host leaves to the next: mappings to close, an opening cut off."""

    model_config = ConfigDict(frozen=True)

    closing: tuple[TailscaleFunnelTarget, ...] = ()
    was_open: bool = False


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
    """Owns one exact HTTPS Funnel mapping without mirroring Tailscale state.

    The person's last word wins. "Local only" is recorded before anything is
    waited for: from then on nothing opens access that was asked for earlier,
    and the mapping is closed until Tailscale confirms it, by the request, by
    `finish_closing` when that is cut off, or by the next Host.
    """

    def __init__(
        self,
        *,
        target: TailscaleFunnelTarget,
        command_runner: TailscaleCommandRunner | None = None,
        origin_probe: FunnelOriginProbe = probe_funnel_origin,
    ) -> None:
        self._target = target
        self._open_wanted = False
        # Mappings to close. An earlier Host may have served from another port.
        self._closing: tuple[TailscaleFunnelTarget, ...] = ()
        self._closing_asked = anyio.Event()
        self._record_path: Path | None = None
        self._opening = False
        self._given_runner = command_runner
        self._command_runner = command_runner or run_tailscale_command
        self._was_open = False
        self._used = False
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
        payload = await self._read_payload()
        mapping = (
            FunnelMapping.UNKNOWN
            if isinstance(payload, RemoteAccessReason)
            else parse_funnel_status(payload, self._target).mapping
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

    async def run_command(self, argv: tuple[str, ...]) -> tuple[int, str, str]:
        """Run a command as this Host does; the broker starts it once taken over."""

        return await self._command_runner(argv)

    async def take_over(self, path: Path, registry: ProcessRegistry) -> None:
        """End what an earlier Host of this Instance left, before serving.

        Its opening command ended before this Host started a process, so
        nothing opens access after the closing.
        """

        self._record_path = path
        if self._given_runner is None:
            self._command_runner = partial(
                run_owned_tailscale_command, registry=registry
            )
        try:
            record = RemoteAccessRecord.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            logger.warning("[remote-access] the record is unreadable: {}", error)
            record = RemoteAccessRecord(closing=(self._target,), was_open=True)
        self._was_open = record.was_open
        self._used = record.was_open or bool(record.closing)
        self._set_closing(record.closing)
        if record.closing:
            await self.refresh()
            if self._closing:
                self._closing_asked.set()

    def _note_opening(self, opening: bool) -> None:
        self._opening = opening
        self._keep_record()

    def _set_closing(self, targets: tuple[TailscaleFunnelTarget, ...]) -> None:
        self._closing = targets
        self._keep_record()

    def _keep_record(self) -> None:
        path = self._record_path
        if path is None:
            return
        try:
            if self._closing or self._opening or self._was_open:
                record = RemoteAccessRecord(
                    closing=self._closing,
                    was_open=self._was_open,
                )
                write_bytes(
                    path,
                    record.model_dump_json().encode(),
                    permissions=0o600,
                    mode=PublicationMode.REPLACE,
                )
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            # This Host goes on; only the next one may not know of it.
            logger.warning("[remote-access] the record is not kept: {}", error)

    def want_open(self) -> None:
        """Take "Anywhere" as the person's last word."""

        self._open_wanted = True
        if self._target in self._closing:
            self._set_closing(
                tuple(target for target in self._closing if target != self._target)
            )

    async def finish_closing(self) -> None:
        """Close what was asked to be closed, whatever became of the request."""

        while True:
            await self._closing_asked.wait()
            self._closing_asked = anyio.Event()
            delay = _CLOSING_FIRST_RETRY_SECONDS
            while self._closing:
                await anyio.sleep(delay)
                async with self._observation_lock:
                    if self._closing:
                        await self._close()
                delay = min(delay * 2, _CLOSING_LAST_RETRY_SECONDS)

    async def refresh(self) -> TailscaleFunnelState:
        async with self._observation_lock:
            return await self._current()

    async def _current(self) -> TailscaleFunnelState:
        return await self._close() if self._closing else await self._refresh()

    async def _refresh(self) -> TailscaleFunnelState:
        payload = await self._read_payload()
        if isinstance(payload, RemoteAccessReason):
            return await self._show(payload)
        return await self._show(parse_funnel_status(payload, self._target))

    async def _read_payload(self) -> Mapping[str, object] | RemoteAccessReason:
        returncode, stdout, stderr = await self._command_runner(
            ("tailscale", "funnel", "status", "--json")
        )
        if returncode != 0:
            return _status_unavailable(stderr)
        try:
            payload = json.loads(stdout)
            if not isinstance(payload, Mapping):
                raise ValueError
            was_open = bool(self._still_open(payload, (self._target, *self._closing)))
            if was_open != self._was_open:
                self._was_open = was_open
                self._keep_record()
            self._used |= was_open
        except ValueError as exc:
            return RemoteAccessReason(
                kind=RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED,
                detail=str(exc) or None,
            )
        return payload

    @staticmethod
    def _still_open(
        payload: Mapping[str, object], targets: tuple[TailscaleFunnelTarget, ...]
    ) -> tuple[TailscaleFunnelTarget, ...]:
        statuses = {target: parse_funnel_status(payload, target) for target in targets}
        return tuple(target for target, status in statuses.items() if status.enabled)

    async def _show(
        self, status: TailscaleFunnelStatus | RemoteAccessReason
    ) -> TailscaleFunnelState:
        if isinstance(status, RemoteAccessReason):
            self._lifecycle.mark(
                "unavailable"
                if status.kind is RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE
                else "failed"
            )
            self._state = TailscaleFunnelState(
                mapping=FunnelMapping.UNKNOWN,
                authorization_url=self._state.authorization_url,
                has_history=self._used,
                failure=status,
            )

            return self._state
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
            failure = self._state.failure
            if (
                failure is not None
                and failure.kind is RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED
            ):
                self._state = TailscaleFunnelState(
                    mapping=status.mapping, failure=failure
                )
                return self._state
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
        self.want_open()
        return await self.open_if_wanted()

    async def open_if_wanted(self) -> TailscaleFunnelState:
        """Open access, unless the person's last word is to keep it local."""

        async with self._observation_lock:
            if self._closing:
                await self._close()
            if not self._open_wanted:
                return await self._current()
            self._origin_wait_started = None
            self._state = TailscaleFunnelState(
                mapping=self._state.mapping,
                authorization_url=self._state.authorization_url,
            )
            opened = await self._enable()
            # Withdrawn while the command ran: what it opened is closed again.
            return await self._current() if self._closing else opened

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
        if current.enabled or not self._open_wanted:
            return current
        self._was_open = True
        self._used = True
        self._note_opening(True)
        try:
            returncode, stdout, stderr = await self._command_runner(
                build_funnel_enable_argv(self._target)
            )
        finally:
            self._note_opening(False)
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
            self._open_wanted = False
            if self._target not in self._closing:
                self._set_closing((*self._closing, self._target))
            async with self._observation_lock:
                try:
                    return await self._current()
                finally:
                    if self._closing:
                        self._closing_asked.set()

    async def _close(self) -> TailscaleFunnelState:
        """Close what is asked to be closed; it stays asked until confirmed."""

        payload = await self._read_payload()
        refusal: str | None = None
        for target in self._closing:
            if isinstance(payload, RemoteAccessReason) and self._was_open:
                # A previously public port may now be shared. Keep the close
                # pending until a fresh observation identifies its targets.
                break
            if not isinstance(payload, RemoteAccessReason):
                status = parse_funnel_status(payload, target)
                if status.conflict:
                    continue
            returncode, stdout, stderr = await self._command_runner(
                build_funnel_disable_argv(target)
            )
            if returncode != 0:
                refusal = stderr.strip() or stdout.strip() or None
            payload = await self._read_payload()
        if not isinstance(payload, RemoteAccessReason):
            # Read here and not before: a later "Anywhere" may have taken one back.
            remaining = self._still_open(payload, self._closing)
            if refusal is None and remaining != self._closing:
                self._set_closing(remaining)
            if not remaining and refusal is None:
                self._state = TailscaleFunnelState()
                return await self._show(parse_funnel_status(payload, self._target))
        elif not self._closing:
            return await self._show(payload)
        else:
            refusal = refusal or payload.detail
        unconfirmed = TailscaleFunnelState(
            failure=RemoteAccessReason(
                kind=RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED, detail=refusal
            ),
            mapping=FunnelMapping.UNKNOWN
            if isinstance(payload, RemoteAccessReason) or not self._was_open
            else FunnelMapping.OPEN,
        )
        if self._state != unconfirmed:
            logger.warning(
                "[remote-access] closing the public address is not confirmed: {}",
                refusal,
            )
        self._lifecycle.mark("failed")
        self._state = unconfirmed
        return self._state
