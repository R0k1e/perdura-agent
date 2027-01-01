"""Non-privileged Tailscale login orchestration for the host dashboard.

The dashboard "Setup remote access" flow must never block an HTTP request on an interactive
`sudo` prompt or a browser-authorization wait. This module runs `tailscale up` WITHOUT sudo
(privileged daemon setup is an install-time concern; the operator is set there so runtime login
needs no root), captures the login URL within a bounded window so the request returns promptly,
and finalizes the session (probe the private IP, enable the remote listener) in a background task
once the user authorizes in their browser.
"""

from __future__ import annotations

import json
import subprocess
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from functools import partial
from typing import Protocol

import anyio
from anyio.abc import Process, TaskGroup
from anyio.streams.text import TextReceiveStream
from loguru import logger
from perdura.contracts.dashboard.backend import (
    RemoteAccessReason,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
)
from pydantic import BaseModel, ConfigDict

from .command import (
    TailscaleCommandRunner,
    end_process,
    extract_tailscale_authorization_url,
    run_tailscale_command,
)
from .tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelState,
    TailscaleFunnelTarget,
)

TAILSCALE_UP_ARGV: tuple[str, ...] = ("tailscale", "up")

LOGIN_CAPTURE_TIMEOUT_SECONDS = 15.0
_ERROR_TAIL_LINES = 10


class TailscaleAuthenticationState(StrEnum):
    AUTHENTICATED = "authenticated"
    NEEDS_LOGIN = "needs-login"
    NOT_RUNNING = "not-running"
    MALFORMED = "malformed"
    UNAVAILABLE = "unavailable"


class RemoteLoginState(BaseModel):
    model_config = ConfigDict(frozen=True)

    phase: RemoteLoginPhase = RemoteLoginPhase.IDLE
    login_url: str | None = None
    failure: RemoteAccessReason | None = None
    login_name: str | None = None
    enable_failure: RemoteAccessReason | None = None


class TailscaleAuthenticationObservation(BaseModel):
    """One `tailscale status --json` read: authentication state plus the
    signed-in account, when authenticated. `login_name` is always the account
    for the current authentication state, not a leftover from a prior read.

    `detail` carries the CLI's diagnostic or the reason its output could
    not be read. It is empty when the reported state speaks for itself.
    """

    model_config = ConfigDict(frozen=True)

    state: TailscaleAuthenticationState
    login_name: str | None = None
    detail: str | None = None


class LoginProcess(Protocol):
    """A running `tailscale up` whose merged stdout/stderr is read line by line."""

    async def readline(self) -> str | None:
        """Next output line, or None at end of stream."""
        ...

    async def wait(self) -> int:
        """Block until the process exits; return its exit code."""
        ...

    async def aclose(self) -> None:
        """Release process resources, terminating it if still running."""
        ...


LoginProcessFactory = Callable[[], Awaitable[LoginProcess]]
AuthenticationStateReader = Callable[[], Awaitable[TailscaleAuthenticationObservation]]


def parse_tailscale_authentication_state(
    payload: Mapping[str, object],
) -> TailscaleAuthenticationState:
    backend_state = payload.get("BackendState")
    if backend_state in ("Stopped", "NoState"):
        return TailscaleAuthenticationState.NOT_RUNNING
    if backend_state in ("NeedsLogin", "NeedsMachineAuth"):
        return TailscaleAuthenticationState.NEEDS_LOGIN
    if backend_state == "InUseOtherUser":
        return TailscaleAuthenticationState.UNAVAILABLE
    if backend_state == "Starting":
        # The daemon can report Funnel mappings before it has an IP address.
        return TailscaleAuthenticationState.AUTHENTICATED
    if backend_state != "Running":
        return TailscaleAuthenticationState.MALFORMED
    ips = payload.get("TailscaleIPs")
    if not isinstance(ips, list) or not all(
        isinstance(address, str) and bool(address) for address in ips
    ):
        return TailscaleAuthenticationState.MALFORMED
    if not ips:
        return TailscaleAuthenticationState.NEEDS_LOGIN
    return TailscaleAuthenticationState.AUTHENTICATED


def parse_tailscale_login_name(payload: Mapping[str, object]) -> str | None:
    """The host's own signed-in account, from the same `tailscale status
    --json` payload `parse_tailscale_authentication_state` reads. Tailscale
    reports it at `User[str(Self.UserID)].LoginName`; `Self.LoginName` does
    not exist in the CLI's JSON shape. Any malformed step returns None rather
    than raising — this is display-only, best-effort data.
    """

    self_info = payload.get("Self")
    if not isinstance(self_info, Mapping):
        return None
    user_id = self_info.get("UserID")
    if not isinstance(user_id, int):
        return None
    users = payload.get("User")
    if not isinstance(users, Mapping):
        return None
    entry = users.get(str(user_id))
    if not isinstance(entry, Mapping):
        return None
    login_name = entry.get("LoginName")
    if not isinstance(login_name, str) or not login_name:
        return None
    return login_name


async def read_tailscale_authentication_state(
    command_runner: TailscaleCommandRunner = run_tailscale_command,
) -> TailscaleAuthenticationObservation:
    """The single authority on whether the Tailscale daemon is answering.

    A stopped daemon is distinct from an observation that cannot establish
    whether access is open. Keep the CLI evidence for both.
    """

    returncode, stdout, stderr = await command_runner(("tailscale", "status", "--json"))
    if returncode == 124 or (returncode != 0 and not stdout.strip()):
        diagnostic = stderr.strip().casefold()
        no_daemon = (
            returncode != 124
            and diagnostic.startswith("failed to connect to local tailscale")
            and "appears to be running" not in diagnostic
        )
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.NOT_RUNNING
            if no_daemon
            else TailscaleAuthenticationState.UNAVAILABLE,
            detail=stderr.strip() or None,
        )
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.MALFORMED,
            detail=str(exc),
        )
    if not isinstance(payload, Mapping):
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.MALFORMED,
            detail=f"tailscale status --json returned {type(payload).__name__}",
        )
    state = parse_tailscale_authentication_state(payload)
    login_name = (
        parse_tailscale_login_name(payload)
        if state is TailscaleAuthenticationState.AUTHENTICATED
        else None
    )
    return TailscaleAuthenticationObservation(state=state, login_name=login_name)


def login_state_from_observation(
    observation: TailscaleAuthenticationObservation,
    current: RemoteLoginState,
) -> RemoteLoginState:
    """Translate one external observation into this host's session state.

    The only place the Tailscale CLI's vocabulary becomes Perdura's. A WAITING
    session survives every non-authenticated observation: the `tailscale up`
    process it waits on is still running and owns the outcome. Every other
    session takes the observation's verdict, so an account never outlives the
    daemon that reported it.
    """

    if observation.state is TailscaleAuthenticationState.AUTHENTICATED:
        return RemoteLoginState(
            phase=RemoteLoginPhase.READY,
            login_name=observation.login_name,
            enable_failure=(
                current.enable_failure
                if current.phase is RemoteLoginPhase.READY
                else None
            ),
        )
    if current.phase in (RemoteLoginPhase.WAITING, RemoteLoginPhase.FAILED):
        return current
    if observation.state is not TailscaleAuthenticationState.NEEDS_LOGIN:
        reason = {
            TailscaleAuthenticationState.NOT_RUNNING: RemoteAccessReasonKind.DAEMON_NOT_RUNNING,
            TailscaleAuthenticationState.UNAVAILABLE: RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE,
            TailscaleAuthenticationState.MALFORMED: RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED,
        }[observation.state]
        return RemoteLoginState(
            phase=RemoteLoginPhase.UNAVAILABLE,
            failure=RemoteAccessReason(
                kind=reason,
                detail=observation.detail,
            ),
        )
    return RemoteLoginState()


class _AnyioLoginProcess:
    """Adapts an anyio subprocess to the LoginProcess line-reader protocol."""

    def __init__(self, process: Process) -> None:
        if process.stdout is None:
            raise ValueError(
                "perdura.infra.transport.remote_access.login._AnyioLoginProcess: process has no stdout pipe; "
                "expected open_process(stdout=PIPE)"
            )
        self._process = process
        self._text = TextReceiveStream(process.stdout)
        self._buffer = ""

    async def readline(self) -> str | None:
        while "\n" not in self._buffer:
            try:
                chunk = await self._text.receive()
            except anyio.EndOfStream:
                if self._buffer:
                    line = self._buffer
                    self._buffer = ""
                    return line
                return None
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition("\n")
        return line

    async def wait(self) -> int:
        return await self._process.wait()

    async def aclose(self) -> None:
        with anyio.CancelScope(shield=True):
            if await end_process(self._process):
                await self._process.aclose()
            else:
                logger.warning(
                    "[remote-access] the sign-in command could not be stopped and "
                    "is still running, pid {}",
                    self._process.pid,
                )


async def _spawn_tailscale_up() -> LoginProcess:
    return await _spawn_tailscale_up_with_policy(no_sudo=True)


async def _spawn_tailscale_up_with_policy(*, no_sudo: bool) -> LoginProcess:
    command = TAILSCALE_UP_ARGV if no_sudo else ("sudo", *TAILSCALE_UP_ARGV)
    process = await anyio.open_process(
        list(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    return _AnyioLoginProcess(process)


def build_tailscale_login_process_factory(*, no_sudo: bool) -> LoginProcessFactory:
    async def spawn() -> LoginProcess:
        return await _spawn_tailscale_up_with_policy(no_sudo=no_sudo)

    return spawn


def build_remote_access_runtime(
    *,
    task_group: TaskGroup,
    port: int,
) -> tuple[TailscaleFunnelController, RemoteLoginController]:
    """Compose the Funnel controller and bounded Tailscale login session."""

    remote_listener = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=port),
    )
    remote_login = RemoteLoginController(
        task_group=task_group,
        status_reader=partial(
            read_tailscale_authentication_state, remote_listener.run_command
        ),
        on_signed_in=remote_listener.open_if_wanted,
    )
    return remote_listener, remote_login


class RemoteLoginController:
    """Drives a single non-blocking `tailscale up` login session.

    start_login() returns within `timeout_seconds` carrying the captured login URL (phase=waiting),
    or the terminal result if the process already finished (phase=ready/failed). When it returns
    waiting, a background task on the lifespan task group awaits authorization, then enables the
    remote listener exactly once on success.
    """

    def __init__(
        self,
        *,
        task_group: TaskGroup,
        process_factory: LoginProcessFactory = _spawn_tailscale_up,
        status_reader: AuthenticationStateReader = read_tailscale_authentication_state,
        timeout_seconds: float = LOGIN_CAPTURE_TIMEOUT_SECONDS,
        on_signed_in: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._task_group = task_group
        self._on_signed_in = on_signed_in
        self._process_factory = process_factory
        self._status_reader = status_reader
        self._timeout_seconds = timeout_seconds
        self._lock = anyio.Lock()
        self._state = RemoteLoginState()
        self._completion_event = anyio.Event()
        self._login_generation = 0
        self._open_on_ready_generation: int | None = None

    def state(self) -> RemoteLoginState:
        return self._state

    async def withdraw_open_wish(self) -> None:
        """Forget a wish to open access after sign-in, and an earlier failure to.

        It waits for nothing: whoever holds the lock may be about to open access.
        """

        self._open_on_ready_generation = None
        if self._state.enable_failure is not None:
            self._state = self._state.model_copy(update={"enable_failure": None})

    async def _open_if_wanted(self, generation: int) -> RemoteAccessReason | None:
        if self._on_signed_in is None or self._open_on_ready_generation != generation:
            return None
        # The wish ends with the opening. A reader that leaves in the middle
        # leaves it to the next one, or to the end of the sign-in.
        try:
            result = await self._on_signed_in()
            self._open_on_ready_generation = None
        except Exception as exc:
            self._open_on_ready_generation = None
            logger.warning(
                "[remote-access] enabling remote access after sign-in failed: {}",
                exc,
            )
            return RemoteAccessReason(
                kind=RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
                detail=str(exc) or type(exc).__name__,
            )
        if (
            isinstance(result, TailscaleFunnelState)
            and result.failure is not None
            and result.failure.kind
            not in {
                RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY,
                RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED,
            }
        ):
            return result.failure
        return None

    async def refresh(self) -> RemoteLoginState:
        """Reconstruct the session from one bounded observation."""

        async with self._lock:
            observation = await self._status_reader()
            was_waiting = self._state.phase is RemoteLoginPhase.WAITING
            generation = self._login_generation
            next_state = login_state_from_observation(observation, self._state)
            if was_waiting and next_state.phase is RemoteLoginPhase.READY:
                enable_failure = await self._open_if_wanted(generation)
                self._state = next_state.model_copy(
                    update={"enable_failure": enable_failure}
                )
                self._completion_event.set()
                return self._state
            if next_state.phase is not RemoteLoginPhase.WAITING:
                self._open_on_ready_generation = None
            self._state = next_state
            return self._state

    async def start_login(self, *, open_on_ready: bool = False) -> RemoteLoginState:
        async with self._lock:
            if self._state.phase == RemoteLoginPhase.WAITING:
                self._open_on_ready_generation = (
                    self._login_generation if open_on_ready else None
                )
                return self._state
            self._completion_event = anyio.Event()
            self._login_generation += 1
            generation = self._login_generation
            self._open_on_ready_generation = generation if open_on_ready else None
            try:
                process = await self._process_factory()
            except OSError as exc:
                self._open_on_ready_generation = None
                self._state = RemoteLoginState(
                    phase=RemoteLoginPhase.FAILED,
                    failure=RemoteAccessReason(
                        kind=RemoteAccessReasonKind.LOGIN_START_FAILED,
                        detail=str(exc),
                    ),
                )
                self._completion_event.set()
                return self._state
            tail: deque[str] = deque(maxlen=_ERROR_TAIL_LINES)
            captured_url: str | None = None
            returncode: int | None = None
            with anyio.move_on_after(self._timeout_seconds):
                while True:
                    line = await process.readline()
                    if line is None:
                        returncode = await process.wait()
                        break
                    tail.append(line)
                    captured_url = extract_tailscale_authorization_url(line)
                    if captured_url is not None:
                        break
            if returncode is not None:
                state = await self._finalize(returncode, captured_url, tail)
                if state.phase is RemoteLoginPhase.READY:
                    self._state = RemoteLoginState(phase=RemoteLoginPhase.WAITING)
                    enable_failure = await self._open_if_wanted(generation)
                    state = state.model_copy(update={"enable_failure": enable_failure})
                else:
                    self._open_on_ready_generation = None
                self._state = state
                self._completion_event.set()
                return state
            self._state = RemoteLoginState(
                phase=RemoteLoginPhase.WAITING, login_url=captured_url
            )
            self._task_group.start_soon(
                self._run_to_completion, process, captured_url, tail, generation
            )
            return self._state

    async def wait_for_completion(self) -> RemoteLoginState:
        if self._state.phase in (RemoteLoginPhase.READY, RemoteLoginPhase.FAILED):
            return self._state
        completion_event = self._completion_event
        await completion_event.wait()
        return self._state

    async def _run_to_completion(
        self,
        process: LoginProcess,
        login_url: str | None,
        tail: deque[str],
        generation: int,
    ) -> None:
        url = login_url
        try:
            while True:
                line = await process.readline()
                if line is None:
                    break
                tail.append(line)
                if url is None:
                    found = extract_tailscale_authorization_url(line)
                    if found is not None:
                        url = found
                        if self._login_generation == generation:
                            self._state = self._state.model_copy(
                                update={"login_url": url}
                            )
            returncode = await process.wait()
        finally:
            await process.aclose()
        final = await self._finalize(returncode, url, tail)
        async with self._lock:
            if final.phase is RemoteLoginPhase.READY:
                enable_failure = await self._open_if_wanted(generation)
                if enable_failure is not None:
                    final = final.model_copy(update={"enable_failure": enable_failure})
            elif self._open_on_ready_generation == generation:
                self._open_on_ready_generation = None
            if self._login_generation == generation and (
                self._state.phase is RemoteLoginPhase.WAITING
                or (
                    final.phase is RemoteLoginPhase.FAILED
                    and self._state.phase is not RemoteLoginPhase.READY
                )
            ):
                self._state = final
            self._completion_event.set()

    async def _finalize(
        self, returncode: int, login_url: str | None, tail: deque[str]
    ) -> RemoteLoginState:
        if returncode != 0:
            detail = " ".join(tail).strip()
            logger.warning(
                f"[remote-login] tailscale up failed (rc={returncode}): {detail}"
            )
            return RemoteLoginState(
                phase=RemoteLoginPhase.FAILED,
                login_url=login_url,
                failure=RemoteAccessReason(
                    kind=RemoteAccessReasonKind.LOGIN_FAILED,
                    detail=detail or None,
                ),
            )
        # The process states no account, and a read made while it ran may have
        # found one already: ask, so that the end of a sign-in never hides it.
        observation = await self._status_reader()
        return RemoteLoginState(
            phase=RemoteLoginPhase.READY, login_name=observation.login_name
        )


__all__ = [
    "LOGIN_CAPTURE_TIMEOUT_SECONDS",
    "TAILSCALE_UP_ARGV",
    "AuthenticationStateReader",
    "LoginProcess",
    "RemoteLoginController",
    "RemoteLoginState",
    "TailscaleAuthenticationObservation",
    "TailscaleAuthenticationState",
    "build_tailscale_login_process_factory",
    "extract_tailscale_authorization_url",
    "login_state_from_observation",
    "parse_tailscale_authentication_state",
    "parse_tailscale_login_name",
    "read_tailscale_authentication_state",
]
