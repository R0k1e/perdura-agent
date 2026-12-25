from __future__ import annotations

import asyncio
import secrets as token_secrets
import shutil
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from time import time
from typing import Protocol

import anyio
from perdura.abi.execution.workdir import PRIVATE_SETUP_ROOT_RELATIVE
from perdura.abi.plugin.gateway import (
    TERMINAL_IM_SETUP_SESSION_STATES,
    GatewayProfile,
    GatewaySessionId,
    GatewaySpecSource,
    IMAccountPermissionIdentity,
    IMConnectivityProof,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMProviderSpec,
    IMSetupContract,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
    IngressQueuesConfig,
    UnsupportedIMOwnerScopeError,
    VerifyConnectivity,
    gateway_profile_id,
)
from perdura.abi.plugin.gateway_catalog import (
    build_setup_contract,
    build_startup_im_adapter,
    list_im_setup_contracts,
    persist_runtime_im_config,
)
from perdura.abi.plugin.gateway_setup_rounds import (
    settlement_round_timeout_seconds,
)
from perdura.abi.plugin.im_profile import (
    IMPluginProfileConfig,
    IMProfileUpsertRequest,
    missing_required_im_fields,
    required_im_field_keys,
)
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
)
from perdura.abi.plugin.security import SecretMask, SecretMaskedError, secret_mask
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.app.application_boundary import MutationCallContext
from perdura.app.gateway_session_use_cases import (
    GatewayProfileActivationCancelled,
    GatewayProfileActivationPort,
)
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.operator_im_setup import OperatorIMSetupAdmission
from perdura.app.setup_dashboard_service import IMProfileSnapshot, SetupDashboardPort
from perdura.contracts.dashboard.plugins import (
    IMSetupRequest,
    IMTestResponse,
)
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import OperationId
from returns.result import Success

_REFRESHABLE_GATEWAY_SETUP_SESSION_STATES = frozenset(
    {
        IMSetupSessionState.EXPIRED,
        IMSetupSessionState.FAILED,
        IMSetupSessionState.CANCELLED,
    }
)


class GatewaySetupConfigurationPort(SetupDashboardPort, Protocol):
    async def admit_operator_setup(
        self,
        call: MutationCallContext,
        request: IMSetupSessionStartRequest,
        session_id: str,
        deadline_at: float,
    ) -> OperatorIMSetupAdmission: ...

    @property
    def instance_dir(self) -> Path: ...

    async def im_profile_snapshot(
        self,
        platform: str,
        name: str,
        *,
        owner: IMProfileOwner,
    ) -> IMProfileSnapshot | None: ...

    def read_secret_values(self) -> dict[str, str]: ...

    def resolve_secret_value(self, name: str | None) -> str | None: ...


def _fresh_provider_account_proof(
    provider_spec: IMProviderSpec,
    *,
    name: str,
    fields: Mapping[str, object],
    returned_fields: Mapping[str, object] | None,
    login_account_identity: IMAccountPermissionIdentity | None,
    authenticated_credential_fields: tuple[str, ...],
) -> bool:
    """Whether this login already proved the exact account and credentials.

    The provider's permission identity, recomputed from the fields about to be
    saved, must equal the identity on the login event. The named credential
    fields must be a non-empty unique subset of the provider-returned fields,
    and each saved value must equal that field's original text. A stripped or
    rewritten credential is not the value the provider authenticated. A caller
    flag cannot satisfy this. Any other shape still takes the provider's real
    verification.
    """

    resolver = provider_spec.permission_identity
    if (
        returned_fields is None
        or login_account_identity is None
        or resolver is None
        or not authenticated_credential_fields
        or len(set(authenticated_credential_fields))
        != len(authenticated_credential_fields)
    ):
        return False
    saved = GatewaySetupCoordinator._normalized_setup_fields(fields)
    returned = GatewaySetupCoordinator._normalized_setup_fields(returned_fields)
    if not set(authenticated_credential_fields).issubset(returned):
        return False
    if any(
        saved.get(field_name) != _returned_credential_text(returned_fields, field_name)
        for field_name in authenticated_credential_fields
    ):
        return False
    try:
        computed = resolver(
            IMPluginProfileConfig(name=name, fields=dict(saved)),
            {},
        )
    except (TypeError, ValueError):
        return False
    return computed == login_account_identity


def _returned_credential_text(
    returned_fields: Mapping[str, object], field_name: str
) -> str | None:
    """Return the provider's original credential text, without rewriting it."""

    if field_name not in returned_fields:
        return None
    value = returned_fields[field_name]
    if not isinstance(value, str):
        return None
    return value


def _fields_need_interactive_login(
    provider_spec: IMProviderSpec,
    fields: dict[str, object],
) -> bool:
    """Decide whether setup.begin must run the interactive (QR) session.

    A provider with a ``run_setup_session`` may still offer a manual credential
    path (e.g. Feishu's app id/secret entry). When its ``needs_interactive_login``
    checker reports the supplied fields already carry credentials, setup.begin
    must persist them via the guide-only path rather than launch the QR flow.
    A provider without a checker has no manual path and is always interactive.
    """
    checker = provider_spec.needs_interactive_login
    if checker is None:
        return True
    return checker(fields)


def _interactive_login_event_kind_value(
    event: IMInteractiveLoginEvent,
) -> str:
    return str(event.kind)


class GatewaySetupSessionRegistry:
    def __init__(self, platform_order: tuple[str, ...] = ()) -> None:
        self._platform_order = platform_order
        self._sessions: dict[str, IMSetupSessionStatus] = {}
        self._requests: dict[str, IMSetupSessionStartRequest] = {}
        self._owner_private_roots: dict[str, Path] = {}
        self._setup_tasks: dict[str, asyncio.Task[None]] = {}
        self._operator_admissions: dict[str, OperatorIMSetupAdmission] = {}
        self._lifecycle_operation_ids: dict[str, OperationId] = {}
        self._lifecycle_deadlines: dict[str, float] = {}
        self._first_actionable: dict[str, IMSetupSessionStatus] = {}
        self._subscribers: dict[str, list[asyncio.Queue[IMSetupSessionStatus]]] = {}

    def put_operator_admission(self, admission: OperatorIMSetupAdmission) -> None:
        if admission.session_id in self._operator_admissions or self.setup_task_started(
            admission.session_id
        ):
            raise PermissionError(
                "Operator setup admission must precede its sole worker"
            )
        self._operator_admissions[admission.session_id] = admission

    def operator_admission(self, session_id: str) -> OperatorIMSetupAdmission | None:
        return self._operator_admissions.get(session_id)

    def clear_operator_admission(self, session_id: str) -> None:
        self._operator_admissions.pop(session_id, None)

    def get(self, session_id: str) -> IMSetupSessionStatus | None:
        return self._sessions.get(session_id)

    def session_ids(self) -> tuple[str, ...]:
        """Every session this registry holds, in registration order."""

        return tuple(self._sessions)

    def put(self, status: IMSetupSessionStatus) -> None:
        # The first terminal state wins. A worker that unwinds after a
        # cancellation can fail on its way out; that failure is the
        # cancellation's consequence and must not replace it. A refresh moves
        # a session back to a non-terminal state before a new worker reports.
        current = self._sessions.get(status.session_id)
        if (
            current is not None
            and current.state in TERMINAL_IM_SETUP_SESSION_STATES
            and status.state in TERMINAL_IM_SETUP_SESSION_STATES
            and status.state is not current.state
        ):
            return
        self._sessions[status.session_id] = status
        if status.session_id in self._lifecycle_operation_ids and status.state in {
            IMSetupSessionState.WAITING_FOR_SCAN,
            IMSetupSessionState.WAITING_FOR_USER_INPUT,
            IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION,
        }:
            timeout = settlement_round_timeout_seconds(
                status.expire_at,
                now=time(),
            )
            if status.session_id not in self._first_actionable or (
                status.browser_challenge is not None
                and status.browser_challenge.is_follow_up
                and (
                    current is None
                    or status.browser_challenge != current.browser_challenge
                )
            ):
                self._lifecycle_deadlines[status.session_id] = time() + timeout
        if status.state == IMSetupSessionState.STARTING:
            self._first_actionable.pop(status.session_id, None)
        elif status.state in {
            IMSetupSessionState.WAITING_FOR_SCAN,
            IMSetupSessionState.WAITING_FOR_USER_INPUT,
            IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION,
        }:
            self._first_actionable.setdefault(status.session_id, status)
        for queue in tuple(self._subscribers.get(status.session_id, ())):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(status)

    def put_request(
        self,
        session_id: str,
        request: IMSetupSessionStartRequest,
    ) -> None:
        self._requests[session_id] = request

    def get_request(self, session_id: str) -> IMSetupSessionStartRequest | None:
        return self._requests.get(session_id)

    def put_owner_private_root(
        self, session_id: str, owner_private_root: Path | None
    ) -> None:
        if owner_private_root is None:
            self._owner_private_roots.pop(session_id, None)
            return
        self._owner_private_roots[session_id] = owner_private_root

    def get_owner_private_root(self, session_id: str) -> Path | None:
        return self._owner_private_roots.get(session_id)

    def register_setup_task(self, session_id: str, task: asyncio.Task[None]) -> None:
        self._setup_tasks[session_id] = task

    def setup_task_started(self, session_id: str) -> bool:
        return session_id in self._setup_tasks

    def put_lifecycle_operation_id(
        self, session_id: str, operation_id: OperationId | None
    ) -> None:
        if self._lifecycle_operation_ids.get(session_id) != operation_id:
            self._lifecycle_deadlines.pop(session_id, None)
        if operation_id is None:
            self._lifecycle_operation_ids.pop(session_id, None)
            return
        self._lifecycle_operation_ids[session_id] = operation_id
        self._lifecycle_deadlines.setdefault(
            session_id,
            time() + settlement_round_timeout_seconds(None, now=time()),
        )

    def get_lifecycle_operation_id(self, session_id: str) -> OperationId | None:
        return self._lifecycle_operation_ids.get(session_id)

    def get_lifecycle_deadline(self, session_id: str) -> float | None:
        return self._lifecycle_deadlines.get(session_id)

    def owns_setup_task(self, session_id: str, task: asyncio.Task[None] | None) -> bool:
        return task is not None and self._setup_tasks.get(session_id) is task

    def subscribe(self, session_id: str) -> asyncio.Queue[IMSetupSessionStatus]:
        queue: asyncio.Queue[IMSetupSessionStatus] = asyncio.Queue(maxsize=16)
        subscribers = self._subscribers.setdefault(session_id, [])
        subscribers.append(queue)
        return queue

    def cancel(self, session_id: str) -> None:
        setup_task = self._setup_tasks.get(session_id)
        if setup_task is not None and not setup_task.done():
            setup_task.cancel()

    async def cancel_and_wait(self, session_id: str) -> None:
        setup_task = self._setup_tasks.pop(session_id, None)
        if setup_task is None:
            return
        if not setup_task.done():
            setup_task.cancel()
        if setup_task is asyncio.current_task():
            return
        await asyncio.gather(setup_task, return_exceptions=True)

    def unsubscribe(
        self, session_id: str, queue: asyncio.Queue[IMSetupSessionStatus]
    ) -> None:
        subscribers = self._subscribers.get(session_id)
        if subscribers is None:
            return
        with suppress(ValueError):
            subscribers.remove(queue)
        if subscribers:
            return
        self._subscribers.pop(session_id, None)

    def platform_order(self, platform: str) -> int:
        try:
            return self._platform_order.index(platform)
        except ValueError:
            return len(self._platform_order)

    async def wait_for_qr(self, session_id: str) -> IMSetupSessionStatus:
        queue = self.subscribe(session_id)
        try:
            status = self._sessions[session_id]
            resolved = self._resolve_qr_wait_status(session_id, status)
            if resolved is not None:
                return resolved
            async with asyncio.timeout(10):
                while True:
                    status = await queue.get()
                    resolved = self._resolve_qr_wait_status(session_id, status)
                    if resolved is not None:
                        return resolved
        except TimeoutError:
            return self._sessions[session_id]
        finally:
            self.unsubscribe(session_id, queue)

    def _resolve_qr_wait_status(
        self,
        session_id: str,
        status: IMSetupSessionStatus,
    ) -> IMSetupSessionStatus | None:
        if status.state in {
            IMSetupSessionState.WAITING_FOR_SCAN,
            IMSetupSessionState.WAITING_FOR_USER_INPUT,
            IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION,
        }:
            return status
        first_actionable = self._first_actionable.get(session_id)
        if (
            first_actionable is not None
            and status.state in TERMINAL_IM_SETUP_SESSION_STATES
        ):
            return first_actionable
        if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
            return status
        return None


class GatewaySetupCoordinator:
    def __init__(
        self,
        configuration: GatewaySetupConfigurationPort,
        plugin_registry: GatewaySpecSource,
        session_registry: GatewaySetupSessionRegistry,
        profile_activator: GatewayProfileActivationPort | None = None,
    ) -> None:
        self._configuration = configuration
        self._plugin_registry = plugin_registry
        self._session_registry = session_registry
        self._profile_activator = profile_activator
        self._start_locks: dict[str, asyncio.Lock] = {}

    def bind_profile_activator(
        self,
        activator: GatewayProfileActivationPort | None,
    ) -> None:
        self._profile_activator = activator

    def gateway_contracts(self) -> tuple[IMSetupContract, ...]:
        return list_im_setup_contracts(self._plugin_registry)

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        status = self._session_registry.get(session_id)
        if status is None:
            raise ValueError(f"setup gateway session not found: {session_id}")
        return status

    def get_setup_session_owner(self, session_id: str) -> IMProfileOwner:
        """Return the owner stored on the canonical setup request.

        A missing request is not an owner. Callers match this value; it is
        never filled from the caller.
        """

        request = self._session_registry.get_request(session_id)
        if request is None:
            raise ValueError(
                "GatewaySetupCoordinator.get_setup_session_owner: "
                f"original request not found for session_id={session_id!r}"
            )
        return request.owner

    async def watch_gateway_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]:
        status = self.get_gateway_session(session_id)
        queue = self._session_registry.subscribe(session_id)
        try:
            yield status
            if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
                return
            while True:
                status = await queue.get()
                yield status
                if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
                    return
        finally:
            self._session_registry.unsubscribe(session_id, queue)

    async def start_gateway_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
        operator_call: MutationCallContext | None = None,
    ) -> IMSetupSessionStatus:
        """Open a session and wait for the first state a person can act on.

        The Dashboard operator path reserves the session, starts its provider
        work directly, and keeps the bounded wait. Agent callers reserve first,
        admit their lifecycle Operation, then call ``start_setup_session`` and
        observe the challenge through the existing Handle round.
        """

        status = await self.reserve_setup_session(
            request,
            owner_private_root=owner_private_root,
        )
        if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
            return status
        if operator_call is not None and request.owner.scope is OwnerScopeKind.CONTEXT:
            admission = await self._configuration.admit_operator_setup(
                operator_call,
                request,
                status.session_id,
                time() + settlement_round_timeout_seconds(None, now=time()),
            )
            self._session_registry.put_operator_admission(admission)
        await self._start_reserved_gateway_session(
            status.session_id,
            lifecycle_operation_id=None,
        )
        return await self._session_registry.wait_for_qr(status.session_id)

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        """Allocate the session identity and resources without provider work."""

        platform = request.platform.strip()
        name = request.name.strip() or "main"
        try:
            provider_spec = self._plugin_registry.require_gateway_spec(platform)
        except ValueError:
            provider_spec = None
        if (
            provider_spec is not None
            and request.owner.scope not in provider_spec.supported_owner_scopes
        ):
            raise UnsupportedIMOwnerScopeError(
                platform=platform,
                owner_scope=request.owner.scope,
            )
        session_id = f"{platform}:{name}:{token_secrets.token_urlsafe(8)}"
        status = IMSetupSessionStatus(
            session_id=session_id,
            platform=platform,
            name=name,
            state=IMSetupSessionState.STARTING,
            message="Starting gateway login flow.",
        )
        self._session_registry.put(status)
        self._session_registry.put_request(
            session_id,
            IMSetupSessionStartRequest(
                platform=platform,
                name=name,
                owner=request.owner,
                fields=dict(request.fields),
                force_new_login=request.force_new_login,
            ),
        )
        self._session_registry.put_owner_private_root(session_id, owner_private_root)
        if provider_spec is None:
            failed = IMSetupSessionStatus(
                session_id=session_id,
                platform=platform,
                name=name,
                state=IMSetupSessionState.FAILED,
                message=f"Unknown IM provider platform={platform!r}",
            )
            self._session_registry.put(failed)
            return failed
        return status

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus:
        """Start reserved provider work after its lifecycle Operation admitted."""

        return await self._start_reserved_gateway_session(
            session_id,
            lifecycle_operation_id=lifecycle_operation_id,
        )

    async def refresh_gateway_session(
        self,
        session_id: str,
        *,
        owner_private_root: Path | None = None,
        operator_call: MutationCallContext | None = None,
    ) -> IMSetupSessionStatus:
        """Replace the challenge and wait for the new one, for the Dashboard."""

        request = self._session_registry.get_request(session_id)
        if request is None:
            raise ValueError(
                "GatewaySetupCoordinator.refresh_gateway_session: "
                f"original request not found for session_id={session_id!r}"
            )
        refreshing = await self.reserve_setup_refresh(
            session_id,
            request.owner,
            owner_private_root=owner_private_root,
        )
        if refreshing.state not in TERMINAL_IM_SETUP_SESSION_STATES:
            if (
                operator_call is not None
                and request.owner.scope is OwnerScopeKind.CONTEXT
            ):
                admission = await self._configuration.admit_operator_setup(
                    operator_call,
                    request,
                    refreshing.session_id,
                    time() + settlement_round_timeout_seconds(None, now=time()),
                )
                self._session_registry.put_operator_admission(admission)
            await self._start_reserved_gateway_session(
                refreshing.session_id,
                lifecycle_operation_id=None,
            )
        return await self._session_registry.wait_for_qr(refreshing.session_id)

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        """Stop the prior worker and reserve a replacement challenge."""

        current = self.get_gateway_session(session_id)
        if current.state not in _REFRESHABLE_GATEWAY_SETUP_SESSION_STATES:
            legal_states = sorted(
                state.value for state in _REFRESHABLE_GATEWAY_SETUP_SESSION_STATES
            )
            raise ValueError(
                "GatewaySetupCoordinator.refresh_gateway_session: "
                f"session_id={session_id!r} current_state={current.state.value!r} "
                f"legal_states={legal_states!r}"
            )
        request = self._session_registry.get_request(session_id)
        if request is None:
            raise ValueError(
                "GatewaySetupCoordinator.refresh_gateway_session: "
                f"original request not found for session_id={session_id!r}"
            )
        if request.owner != owner:
            raise PermissionError(
                "GatewaySetupCoordinator.refresh_gateway_session: session "
                f"owner does not match caller; session_id={session_id!r}"
            )
        provider_spec = self._plugin_registry.require_gateway_spec(current.platform)
        if provider_spec.run_setup_session is None:
            raise ValueError(
                "GatewaySetupCoordinator.refresh_gateway_session: "
                f"platform={current.platform!r} does not support QR refresh"
            )
        if not _fields_need_interactive_login(provider_spec, dict(request.fields)):
            raise ValueError(
                "GatewaySetupCoordinator.refresh_gateway_session: "
                f"platform={current.platform!r} does not require interactive login"
            )
        await self._session_registry.cancel_and_wait(session_id)
        refreshing = current.model_copy(
            update={
                "state": IMSetupSessionState.STARTING,
                "message": f"Refreshing {current.platform} sign-in.",
                "qr_content": None,
                "qr_artifact": None,
                "browser_challenge": None,
                "expire_at": None,
                "recovery_code": "",
            }
        )
        self._session_registry.put(refreshing)
        self._session_registry.put_lifecycle_operation_id(session_id, None)
        self._session_registry.clear_operator_admission(session_id)
        self._session_registry.put_request(
            session_id,
            request.model_copy(update={"force_new_login": True}),
        )
        if owner_private_root is not None:
            self._session_registry.put_owner_private_root(
                session_id, owner_private_root
            )
        return refreshing

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus:
        """Start a reserved replacement only after its lifecycle admission."""

        return await self._start_reserved_gateway_session(
            session_id,
            lifecycle_operation_id=lifecycle_operation_id,
        )

    async def _start_reserved_gateway_session(
        self,
        session_id: str,
        *,
        lifecycle_operation_id: OperationId | None,
    ) -> IMSetupSessionStatus:
        lock = self._start_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            current = self.get_gateway_session(session_id)
            if current.state in TERMINAL_IM_SETUP_SESSION_STATES:
                return current
            if current.state is not IMSetupSessionState.STARTING:
                raise ValueError(
                    "GatewaySetupCoordinator.start_setup_session: "
                    f"session_id={session_id!r} current_state={current.state.value!r} "
                    "expected='starting'"
                )
            if self._session_registry.setup_task_started(session_id):
                existing_operation = self._session_registry.get_lifecycle_operation_id(
                    session_id
                )
                if lifecycle_operation_id is not None and (
                    existing_operation != lifecycle_operation_id
                ):
                    raise ValueError(
                        "GatewaySetupCoordinator.start_setup_session: "
                        f"session_id={session_id!r} is already owned by another "
                        "lifecycle Operation"
                    )
                return current
            request = self._session_registry.get_request(session_id)
            if request is None:
                raise ValueError(
                    "GatewaySetupCoordinator.start_setup_session: "
                    f"reserved request not found for session_id={session_id!r}"
                )
            try:
                provider_spec = self._plugin_registry.require_gateway_spec(
                    current.platform
                )
            except ValueError:
                failed = current.model_copy(
                    update={
                        "state": IMSetupSessionState.FAILED,
                        "message": (
                            f"Unknown IM provider platform={current.platform!r}"
                        ),
                    }
                )
                self._session_registry.put(failed)
                return failed
            if lifecycle_operation_id is not None:
                self._session_registry.put_lifecycle_operation_id(
                    session_id,
                    lifecycle_operation_id,
                )
            owner_private_root = self._session_registry.get_owner_private_root(
                session_id
            )
            if (
                provider_spec.run_setup_session is not None
                and _fields_need_interactive_login(provider_spec, dict(request.fields))
            ):
                task = asyncio.create_task(
                    self._run_gateway_setup_session(
                        session_id,
                        current.name,
                        platform=current.platform,
                        fields=dict(request.fields),
                        force_new_login=request.force_new_login,
                        owner_private_root=owner_private_root,
                    ),
                    name=f"plugin-gateway-qr:{current.platform}:{current.name}",
                )
            else:
                task = asyncio.create_task(
                    self._run_guide_only_session(
                        session_id,
                        platform=current.platform,
                        name=current.name,
                        fields=dict(request.fields),
                    ),
                    name=(
                        f"plugin-gateway-credentials:{current.platform}:{current.name}"
                    ),
                )
            self._session_registry.register_setup_task(session_id, task)
            return current

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        current = self.get_gateway_session(session_id)
        if current.state is IMSetupSessionState.CANCELLED:
            return current
        if current.state in TERMINAL_IM_SETUP_SESSION_STATES:
            return current
        cancelled = current.model_copy(
            update={
                "state": IMSetupSessionState.CANCELLED,
                "message": f"{current.platform} setup session cancelled.",
                "recovery_code": "setup_cancelled",
            }
        )
        self._session_registry.put(cancelled)
        self._session_registry.cancel(session_id)
        return cancelled

    async def cancel_gateway_session_and_wait(
        self, session_id: str
    ) -> IMSetupSessionStatus:
        status = self.cancel_gateway_session(session_id)
        await self._session_registry.cancel_and_wait(session_id)
        return status

    async def test_gateway(self, request: IMSetupRequest) -> IMTestResponse:
        platform = request.platform.strip()
        name = request.name.strip() or "main"
        if not request.enabled:
            return IMTestResponse(
                ok=True,
                platform=platform,
                name=name,
                message="IM gateway is skipped.",
                guide="No IM bridge will be started.",
            )
        if not platform:
            return IMTestResponse(
                ok=False,
                platform=platform,
                name=name,
                message="Gateway platform is required.",
                guide="Choose one IM provider.",
            )
        if not await self._interactive_login_ready(platform, name):
            return IMTestResponse(
                ok=False,
                platform=platform,
                name=name,
                message=(
                    "Interactive login must complete before this gateway can be tested."
                ),
                guide=(
                    "Start provider login, complete the interactive confirmation, "
                    "then run Test and save again."
                ),
            )
        mask = secret_mask(())
        try:
            fields, mask = self._resolved_gateway_setup_fields(request)
            self._startup_args_from_gateway_fields(request, fields)
        except Exception as exc:
            return IMTestResponse(
                ok=False,
                platform=platform,
                name=name,
                message=f"Gateway smoke test failed: {self._setup_error_text(exc, mask)}",
                guide="Fix the highlighted provider fields and test again.",
            )
        session_id = f"{platform}:{name}:{token_secrets.token_urlsafe(8)}"
        status = IMSetupSessionStatus(
            session_id=session_id,
            platform=platform,
            name=name,
            state=IMSetupSessionState.STARTING,
            recovery_code="verify_connectivity",
            message=f"Validating {platform} credentials.",
        )
        self._session_registry.put(status)
        verify = self._plugin_registry.require_gateway_spec(
            platform
        ).verify_connectivity
        checked = (
            None
            if verify is None
            else await self._verified_account(status, verify, fields=fields, mask=mask)
        )
        if isinstance(checked, IMSetupSessionStatus):
            final = checked
        else:
            # A test saves nothing and starts no receiver.
            final = status.model_copy(
                update={
                    "state": IMSetupSessionState.COMPLETED,
                    "recovery_code": "",
                    "message": mask.text(
                        f"{platform} profile {name} has every required field."
                        if checked is None
                        else checked.summary
                    ),
                }
            )
            self._session_registry.put(final)
        return IMTestResponse(
            ok=final.state != IMSetupSessionState.FAILED,
            platform=platform,
            name=name,
            message=final.message,
            guide=final.guide,
            recovery_code=final.recovery_code,
            session_id=GatewaySessionId(session_id),
            state=final.state,
        )

    async def _run_gateway_setup_session(
        self,
        session_id: str,
        name: str,
        *,
        platform: str,
        fields: dict[str, object],
        force_new_login: bool,
        owner_private_root: Path | None = None,
    ) -> None:
        provider_spec = self._plugin_registry.require_gateway_spec(platform)
        run_setup_session = provider_spec.run_setup_session
        if run_setup_session is None:
            self._session_registry.put(
                IMSetupSessionStatus(
                    session_id=session_id,
                    platform=platform,
                    name=name,
                    state=IMSetupSessionState.FAILED,
                    message=(
                        "Gateway setup session is unavailable: "
                        f"platform={platform!r} has no setup session provider."
                    ),
                )
            )
            return
        mask = self._setup_fields_mask(platform, fields)
        args: dict[str, object] = dict(fields)
        if force_new_login:
            args["force_new_login"] = True
        try:
            async for event in run_setup_session(
                name,
                args,
                str(self._configuration.instance_dir),
            ):
                acquired_fields = {**fields, **event.fields}
                mask = secret_mask(
                    (
                        *mask.forms,
                        *self._setup_fields_mask(
                            platform,
                            acquired_fields,
                            credential_fields=event.authenticated_credential_fields,
                        ).forms,
                    )
                )
                self._apply_gateway_setup_event(
                    session_id,
                    platform=platform,
                    name=name,
                    event=replace(
                        self._materialize_setup_event_artifacts(
                            event,
                            owner_private_root=owner_private_root,
                        ),
                        message=mask.text(event.message),
                    ),
                )
                if (
                    _interactive_login_event_kind_value(event)
                    == IMInteractiveLoginEventKind.CREDENTIALS_READY.value
                ):
                    acquired = self._normalized_setup_fields(
                        {**dict(fields), **event.fields}
                    )
                    await self._finalize_with_connectivity_check(
                        session_id,
                        platform=platform,
                        name=name,
                        fields=acquired,
                        save_setup=self._profile_upsert_for_session(
                            session_id,
                            platform=platform,
                            name=name,
                            fields=dict(acquired),
                            setup_principal=event.setup_principal,
                            account_identity=event.account_identity,
                        ),
                        login_account_identity=event.account_identity,
                        authenticated_credential_fields=event.authenticated_credential_fields,
                        returned_fields=event.fields,
                        mask=mask,
                    )
                    return
        except Exception as exc:
            self._session_registry.put(
                self._setup_task_failure_status(
                    session_id, platform, name, exc, mask=mask
                )
            )

    async def _run_guide_only_session(
        self,
        session_id: str,
        *,
        platform: str,
        name: str,
        fields: dict[str, object],
    ) -> None:
        """Run the credential path's provider work off the caller's call.

        The connectivity check, the profile upsert and the runtime activation
        are provider and disk work; running them here is what lets the call
        that opened the session return before the provider answers.
        """

        mask = self._setup_fields_mask(platform, fields)
        try:
            guide_status = await self._start_guide_only_session(
                session_id,
                platform=platform,
                name=name,
                fields=fields,
                mask=mask,
            )
        except Exception as exc:
            self._session_registry.put(
                self._setup_task_failure_status(
                    session_id, platform, name, exc, mask=mask
                )
            )
            return
        self._session_registry.put(self._masked_setup_status(guide_status, mask))

    def _setup_task_failure_status(
        self,
        session_id: str,
        platform: str,
        name: str,
        exc: Exception,
        *,
        mask: SecretMask,
    ) -> IMSetupSessionStatus:
        """Normalize an escaped setup-task failure to a terminal FAILED status.

        The detached setup task must never die silently and leave the session in
        a non-terminal state; any unexpected failure becomes a FAILED session
        with a diagnostic so the Agent can stop or retry instead of polling
        forever.
        """
        previous = self._session_registry.get(session_id)
        base = previous or IMSetupSessionStatus(
            session_id=session_id,
            platform=platform,
            name=name,
            state=IMSetupSessionState.FAILED,
        )
        return base.model_copy(
            update={
                "state": IMSetupSessionState.FAILED,
                "guide": "retry_provider_login",
                "message": (
                    "GatewaySetupCoordinator._run_gateway_setup_session: setup task "
                    f"failed for platform={platform!r} name={name!r}; "
                    f"{type(exc).__name__}: {self._setup_error_text(exc, mask)}"
                ),
            }
        )

    @staticmethod
    def _materialize_setup_event_artifacts(
        event: IMInteractiveLoginEvent,
        *,
        owner_private_root: Path | None,
    ) -> IMInteractiveLoginEvent:
        if owner_private_root is None or not event.qr_artifact:
            return event
        source = Path(event.qr_artifact).resolve()
        if not source.is_file():
            raise FileNotFoundError(
                "GatewaySetupCoordinator._materialize_setup_event_artifacts: "
                f"QR artifact is absent; source={source!s}"
            )
        target_directory = owner_private_root.resolve() / PRIVATE_SETUP_ROOT_RELATIVE
        make_directories(target_directory)
        target = target_directory / source.name
        shutil.copy2(source, target)
        return replace(event, qr_artifact=str(target))

    def _apply_gateway_setup_event(
        self,
        session_id: str,
        *,
        platform: str,
        name: str,
        event: IMInteractiveLoginEvent,
    ) -> None:
        """Publish what one provider event says, without committing anything.

        A setup session in flight owns its own state; the connection reaches
        durable storage once, at finalization, so an abandoned or rejected
        login leaves no profile behind.
        """
        event_kind = _interactive_login_event_kind_value(event)
        if event_kind == IMInteractiveLoginEventKind.WAITING_FOR_BROWSER.value:
            challenge = event.browser_challenge
            if challenge is None or not (
                challenge.verification_uri.strip() and challenge.user_code.strip()
            ):
                raise ValueError(
                    "Browser sign-in requires a verification page and code."
                )
            self._session_registry.put(
                IMSetupSessionStatus(
                    session_id=session_id,
                    platform=platform,
                    name=name,
                    state=IMSetupSessionState.WAITING_FOR_USER_INPUT,
                    browser_challenge=challenge,
                    expire_at=event.expire_at,
                    recovery_code=event.recovery_code,
                    message=event.message,
                )
            )
            return
        if event_kind == IMInteractiveLoginEventKind.WAITING_FOR_SCAN.value:
            if not (
                (event.qr_content or "").strip() or (event.qr_artifact or "").strip()
            ):
                raise ValueError("QR sign-in requires QR content or an artifact.")
            self._session_registry.put(
                IMSetupSessionStatus(
                    session_id=session_id,
                    platform=platform,
                    name=name,
                    state=IMSetupSessionState.WAITING_FOR_SCAN,
                    qr_content=event.qr_content,
                    qr_artifact=event.qr_artifact,
                    expire_at=event.expire_at,
                    recovery_code=event.recovery_code,
                    message=event.message,
                )
            )
            return
        if event_kind == IMInteractiveLoginEventKind.CREDENTIALS_READY.value:
            self._session_registry.put(
                IMSetupSessionStatus(
                    session_id=session_id,
                    platform=platform,
                    name=name,
                    state=IMSetupSessionState.READY,
                    recovery_code=event.recovery_code,
                    message=event.message,
                )
            )
            return
        previous = self.get_gateway_session(session_id)
        target_state = (
            IMSetupSessionState.EXPIRED
            if event_kind == IMInteractiveLoginEventKind.EXPIRED.value
            else IMSetupSessionState.FAILED
        )
        self._session_registry.put(
            previous.model_copy(
                update={
                    "state": target_state,
                    "browser_challenge": None,
                    "recovery_code": event.recovery_code,
                    "message": event.message,
                }
            )
        )

    async def _start_guide_only_session(
        self,
        session_id: str,
        *,
        platform: str,
        name: str,
        fields: dict[str, object],
        mask: SecretMask,
    ) -> IMSetupSessionStatus:
        provider_spec = self._plugin_registry.require_gateway_spec(platform)
        if not fields:
            existing_profile = await self._existing_profile(session_id, platform, name)
            if (
                existing_profile is not None
                and existing_profile.enabled
                and existing_profile.configured
            ):
                await self._activate_profile(
                    session_id=session_id,
                    platform=platform,
                    name=name,
                )
                return IMSetupSessionStatus(
                    session_id=session_id,
                    platform=platform,
                    name=name,
                    state=IMSetupSessionState.COMPLETED,
                    guide="connect_profile",
                    message=self._completed_session_discovery_message(
                        platform=platform,
                        name=name,
                        prefix=f"{platform} profile {name} is already configured.",
                        startup_requested=provider_spec.build_startup_adapter
                        is not None,
                    ),
                )
        contract = build_setup_contract(provider_spec)
        normalized_fields = self._normalized_setup_fields(fields)
        missing = missing_required_im_fields(
            contract, fields=normalized_fields, secret_refs={}
        )
        if missing:
            return IMSetupSessionStatus(
                session_id=session_id,
                platform=platform,
                name=name,
                state=IMSetupSessionState.FAILED,
                recovery_code="missing_required_fields",
                missing_fields=missing,
                message=f"Run setup.begin again with {', '.join(missing)}.",
            )
        validation_error = self._guide_only_validation_error(
            contract,
            fields=fields,
        )
        if validation_error is not None:
            return IMSetupSessionStatus(
                session_id=session_id,
                platform=platform,
                name=name,
                state=IMSetupSessionState.FAILED,
                guide="retry_provider_login",
                message=(
                    "GatewaySetupCoordinator._start_guide_only_session: "
                    f"invalid fields for platform={platform!r} name={name!r}; "
                    f"{validation_error}"
                ),
            )
        # Canonical naming is not authentication. The finalized write
        # still requires its actual operator or authenticated setup source.
        return await self._finalize_with_connectivity_check(
            session_id,
            platform=platform,
            name=name,
            fields=dict(normalized_fields),
            mask=mask,
            save_setup=self._profile_upsert_for_session(
                session_id,
                platform=platform,
                name=name,
                fields=dict(normalized_fields),
                account_identity=(
                    provider_spec.permission_identity(
                        IMPluginProfileConfig(
                            name=name, fields=dict(normalized_fields)
                        ),
                        {},
                    )
                    if provider_spec.permission_identity is not None
                    and (
                        self._session_registry.operator_admission(session_id)
                        is not None
                        or self._required_session_request(session_id).owner.scope
                        is OwnerScopeKind.INSTANCE
                    )
                    else None
                ),
            ),
        )

    async def _verified_account(
        self,
        current: IMSetupSessionStatus,
        verify: VerifyConnectivity,
        *,
        fields: Mapping[str, object],
        mask: SecretMask,
    ) -> IMConnectivityProof | IMSetupSessionStatus:
        """The vendor's proof of these credentials, or the session it failed."""

        try:
            result = await verify(dict(fields))
        except Exception as exc:
            rejected = self._setup_task_failure_status(
                current.session_id, current.platform, current.name, exc, mask=mask
            )
            self._session_registry.put(rejected)
            return rejected
        # `returns.Result` narrows the wrong branch's `_inner_value` type when
        # destructured via `match Success(x)/Failure(x)` pattern capture (ty
        # widens to the base class's `_ValueType_co | _ErrorType_co`
        # annotation instead of the subclass override), so branch on
        # `isinstance` and pull the value through the correctly-typed
        # `unwrap`/`failure` accessors instead.
        if not isinstance(result, Success):
            rejected = current.model_copy(
                update={
                    "state": IMSetupSessionState.FAILED,
                    "guide": "retry_provider_login",
                    "message": upstream_error_text(
                        body=None,
                        text=str(result.failure()),
                        error_type=type(result.failure()).__name__,
                        credentials=mask.forms,
                    ).message,
                }
            )
            self._session_registry.put(rejected)
            return rejected
        return result.unwrap()

    async def _finalize_with_connectivity_check(
        self,
        session_id: str,
        *,
        platform: str,
        name: str,
        fields: Mapping[str, object],
        save_setup: IMProfileUpsertRequest,
        login_account_identity: IMAccountPermissionIdentity | None = None,
        authenticated_credential_fields: tuple[str, ...] = (),
        returned_fields: Mapping[str, object] | None = None,
        mask: SecretMask | None = None,
    ) -> IMSetupSessionStatus:
        """Save the profile once credential authentication has a real source.

        A provider login that already names the exact returned account and
        credential fields is that source. Supplied credentials, and any login
        whose identity does not match those fields, still take the provider's
        verification. A restored profile is not rechecked here; its transport
        startup is the validation it already retained. Neither authentication
        nor transport startup is messaging verification or session discovery.
        Startup failure, cancellation, and restart stay on this finalizer and
        do not start a second receiver.

        This is the single point at which a setup session's fields become a
        stored connection: a session that never reaches here — cancelled,
        expired, rejected by the provider, or abandoned — leaves no profile.
        """
        used = self._setup_fields_mask(
            platform, fields, credential_fields=authenticated_credential_fields
        )
        mask = used if mask is None else secret_mask((*mask.forms, *used.forms))
        provider_spec = self._plugin_registry.require_gateway_spec(platform)
        current = self.get_gateway_session(session_id)
        fresh_proof = _fresh_provider_account_proof(
            provider_spec,
            name=name,
            fields=fields,
            returned_fields=returned_fields,
            login_account_identity=login_account_identity,
            authenticated_credential_fields=authenticated_credential_fields,
        )
        accepted_identity = login_account_identity if fresh_proof else None
        accepted_credential_fields = (
            authenticated_credential_fields if fresh_proof else ()
        )
        verify = None if fresh_proof else provider_spec.verify_connectivity
        if fresh_proof:
            prefix = (
                f"{platform} profile {name} authenticated for the returned account."
            )
        elif verify is not None:
            proof = await self._verified_account(
                current, verify, fields=fields, mask=mask
            )
            if isinstance(proof, IMSetupSessionStatus):
                return proof
            if proof.account_identity is not None:
                if (
                    save_setup.account_identity is not None
                    and save_setup.account_identity != proof.account_identity
                ):
                    raise ValueError(
                        "Authenticated IM account differs from the completed login identity"
                    )
                save_setup = save_setup.model_copy(
                    update={"account_identity": proof.account_identity}
                )
                accepted_identity = proof.account_identity
                accepted_credential_fields = proof.authenticated_credential_fields
            prefix = proof.summary
        else:
            prefix = f"{platform} profile {name} configured."
        authenticated_profile = None
        if accepted_identity is not None:
            if not accepted_credential_fields:
                raise ValueError(
                    "Authenticated provider proof has no credential field provenance"
                )
            authenticated_profile = VerifiedMessagingProfile(
                platform=platform,
                profile_name=name,
                owner=save_setup.owner,
                account_identity=accepted_identity.principal,
                service_identity=accepted_identity.service,
                verified_fields=tuple(
                    sorted(
                        (key, value)
                        for key, value in fields.items()
                        if isinstance(value, str)
                    )
                ),
                authenticated_credential_fields=accepted_credential_fields,
            )
        final = await self._apply_finalized_profile(
            current,
            platform=platform,
            name=name,
            save_setup=save_setup,
            prefix=prefix,
            authenticated_profile=authenticated_profile,
        )
        final = self._masked_setup_status(final, mask)
        self._session_registry.put(final)
        return final

    async def _apply_finalized_profile(
        self,
        current: IMSetupSessionStatus,
        *,
        platform: str,
        name: str,
        save_setup: IMProfileUpsertRequest,
        prefix: str,
        authenticated_profile: VerifiedMessagingProfile | None = None,
    ) -> IMSetupSessionStatus:
        """Persist and start the profile, normalizing any failure to FAILED.

        Setup completion is a system boundary: a persistence or runtime-start
        failure must surface as a terminal FAILED session carrying a diagnostic
        and a retry guide, never escape and wedge the session in a non-terminal
        state that leaves the Agent polling forever.
        """
        provider_spec = self._plugin_registry.require_gateway_spec(platform)
        startup_requested = (
            provider_spec.build_startup_adapter is not None
            and self._profile_activator is not None
        )
        lifecycle_operation_id = self._session_registry.get_lifecycle_operation_id(
            current.session_id
        )
        continuation_deadline_at = self._session_registry.get_lifecycle_deadline(
            current.session_id
        )
        operator_admission = self._session_registry.operator_admission(
            current.session_id
        )
        try:
            if operator_admission is not None:
                if (
                    lifecycle_operation_id is not None
                    or not self._session_registry.owns_setup_task(
                        current.session_id, asyncio.current_task()
                    )
                    or time() > operator_admission.deadline_at
                    or self.get_gateway_session(current.session_id).state
                    in {
                        IMSetupSessionState.CANCELLED,
                        IMSetupSessionState.FAILED,
                        IMSetupSessionState.EXPIRED,
                    }
                ):
                    raise PermissionError(
                        "Operator setup continuation is no longer live"
                    )
                with anyio.CancelScope(shield=True):
                    saved = await self._configuration.upsert_im_profile(
                        save_setup,
                        authenticated_profile=authenticated_profile,
                        session_id=current.session_id,
                        operator_admission=operator_admission,
                    )
            elif lifecycle_operation_id is None:
                saved = await self._configuration.upsert_im_profile(
                    save_setup, authenticated_profile=authenticated_profile
                )
            else:
                task = asyncio.current_task()
                if not self._session_registry.owns_setup_task(current.session_id, task):
                    raise PermissionError(
                        "IM setup profile write requires its current provider worker"
                    )
                if (
                    continuation_deadline_at is None
                    or time() > continuation_deadline_at
                ):
                    raise TimeoutError(
                        "IM setup provider phase deadline expired before profile write"
                    )
                with anyio.CancelScope(shield=True):
                    saved = await self._configuration.upsert_im_profile(
                        save_setup,
                        lifecycle_operation_id=lifecycle_operation_id,
                        session_id=current.session_id,
                        continuation_deadline_at=continuation_deadline_at,
                        authenticated_profile=authenticated_profile,
                    )
        except Exception as exc:
            return current.model_copy(
                update={
                    "state": IMSetupSessionState.FAILED,
                    "guide": "retry_provider_login",
                    "message": (
                        "GatewaySetupCoordinator._apply_finalized_profile: setup "
                        f"finalize failed for platform={platform!r} name={name!r}; "
                        f"{type(exc).__name__}: {exc}"
                    ),
                }
            )
        if startup_requested:
            try:
                await self._activate_profile(
                    session_id=current.session_id,
                    platform=platform,
                    name=name,
                )
            except asyncio.CancelledError:
                self._session_registry.put(
                    current.model_copy(
                        update={
                            "state": IMSetupSessionState.CANCELLED,
                            "guide": "connect_profile",
                            "secret_refs": dict(saved.secret_refs),
                            "message": (
                                f"{platform} profile {name} was saved. Setup was "
                                "cancelled while runtime activation was in progress."
                            ),
                        }
                    )
                )
                raise
            except GatewayProfileActivationCancelled:
                return current.model_copy(
                    update={
                        "state": IMSetupSessionState.CANCELLED,
                        "guide": "connect_profile",
                        "secret_refs": dict(saved.secret_refs),
                        "message": (
                            f"{platform} profile {name} was saved. Setup was "
                            "cancelled because its Context closed during "
                            "runtime activation."
                        ),
                    }
                )
            except Exception as exc:
                return current.model_copy(
                    update={
                        "state": IMSetupSessionState.FAILED,
                        "guide": "connect_profile",
                        "secret_refs": dict(saved.secret_refs),
                        "message": (
                            f"{platform} profile {name} was saved, but runtime "
                            "activation failed; "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    }
                )
        return current.model_copy(
            update={
                "state": IMSetupSessionState.COMPLETED,
                "guide": "connect_profile",
                "secret_refs": dict(saved.secret_refs),
                "message": self._completed_session_discovery_message(
                    platform=platform,
                    name=name,
                    prefix=prefix,
                    startup_requested=startup_requested,
                ),
            }
        )

    @staticmethod
    def _completed_session_discovery_message(
        *,
        platform: str,
        name: str,
        prefix: str,
        startup_requested: bool,
    ) -> str:
        if not startup_requested:
            return (
                f"{prefix} After setup completes, call "
                f"comms.{platform}.connect(name='{name}') to verify the saved profile."
            )
        return (
            f"{prefix} The receiving transport has started; messaging is not yet "
            "verified. When setup records a verified person, activate that person "
            "with a short localized greeting and await provider acknowledgement. "
            "Otherwise inspect profile.sessions() and select the intended "
            "conversation explicitly; if no counterpart is known, ask the intended "
            "person for an incoming message to identify the conversation."
        )

    async def _activate_profile(
        self,
        *,
        session_id: str,
        platform: str,
        name: str,
    ) -> None:
        activator = self._profile_activator
        if activator is None:
            return
        await activator.activate(
            GatewayProfile(
                profile_id=gateway_profile_id(
                    self._required_session_request(session_id).owner, platform, name
                ),
                owner=self._required_session_request(session_id).owner,
                platform=platform,
                connection_name=name,
            ),
            owner=self._required_session_request(session_id).owner,
            operation_id=OperationId(f"gateway-profile-activation:{session_id}"),
        )

    @staticmethod
    def _normalized_setup_fields(fields: Mapping[str, object]) -> dict[str, str]:
        """Reduce a submission to the named string values it actually carries."""
        normalized: dict[str, str] = {}
        for raw_key, raw_value in fields.items():
            field_name = str(raw_key).strip()
            if not field_name:
                continue
            if raw_value is None:
                continue
            field_value = str(raw_value).strip()
            if not field_value:
                continue
            normalized[field_name] = field_value
        return normalized

    @staticmethod
    def _guide_only_validation_error(
        contract: IMSetupContract,
        *,
        fields: dict[str, object],
    ) -> str | None:
        declared_fields = {field.key: field for field in contract.fields}
        submitted_keys = tuple(str(raw_key).strip() for raw_key in fields)
        if any(not key for key in submitted_keys):
            return "field names must be non-empty strings"
        unknown_fields = tuple(
            sorted(key for key in submitted_keys if key not in declared_fields)
        )
        if unknown_fields:
            return f"unknown fields={unknown_fields!r}"
        invalid_values = tuple(
            sorted(
                key
                for raw_key, raw_value in fields.items()
                if (key := str(raw_key).strip())
                and (
                    raw_value is None
                    or not isinstance(raw_value, (bool, float, int, str))
                    or not str(raw_value).strip()
                )
            )
        )
        if invalid_values:
            return f"empty or non-scalar fields={invalid_values!r}"
        return None

    async def _existing_profile(
        self,
        session_id: str,
        platform: str,
        name: str,
    ) -> IMProfileSnapshot | None:
        request = self._required_session_request(session_id)
        return await self._configuration.im_profile_snapshot(
            platform,
            name,
            owner=request.owner,
        )

    def _profile_upsert_for_session(
        self,
        session_id: str,
        *,
        platform: str,
        name: str,
        fields: dict[str, str],
        setup_principal: str = "",
        account_identity: IMAccountPermissionIdentity | None = None,
    ) -> IMProfileUpsertRequest:
        request = self._required_session_request(session_id)
        return IMProfileUpsertRequest(
            platform=platform,
            enabled=True,
            name=name,
            owner=request.owner,
            fields=fields,
            setup_principal=setup_principal,
            account_identity=account_identity,
        )

    def _required_session_request(
        self,
        session_id: str,
    ) -> IMSetupSessionStartRequest:
        request = self._session_registry.get_request(session_id)
        if request is None:
            raise ValueError(
                "GatewaySetupCoordinator requires the original scoped setup "
                f"request; session_id={session_id!r}"
            )
        return request

    async def _interactive_login_ready(self, platform: str, name: str) -> bool:
        provider_spec = self._plugin_registry.require_gateway_spec(platform)
        checker = provider_spec.needs_interactive_login
        if checker is None:
            return True
        saved = await self._configuration.im_profile_snapshot(
            platform,
            name,
            owner=IMProfileOwner.instance(),
        )
        if saved is None:
            return False
        if not saved.enabled:
            return False
        resolved_fields: dict[str, object] = dict(saved.fields)
        resolved_fields.update(saved.secret_refs)
        return not checker(resolved_fields)

    @staticmethod
    def _setup_error_text(error: Exception, mask: SecretMask) -> str:
        return upstream_error_text(
            body=None,
            text=str(error),
            error_type=type(error).__name__,
            credentials=mask.forms,
        ).message

    @staticmethod
    def _masked_setup_status(
        status: IMSetupSessionStatus, mask: SecretMask
    ) -> IMSetupSessionStatus:
        return status.model_copy(update={"message": mask.text(status.message)})

    def _setup_fields_mask(
        self,
        platform: str,
        fields: Mapping[str, object],
        *,
        credential_fields: tuple[str, ...] = (),
    ) -> SecretMask:
        contract = build_setup_contract(
            self._plugin_registry.require_gateway_spec(platform)
        )
        names = {item.key for item in contract.fields if item.secret} | set(
            credential_fields
        )
        return secret_mask(
            value
            for key, value in fields.items()
            if key in names and isinstance(value, str)
        )

    def _resolved_gateway_setup_fields(
        self, request: IMSetupRequest
    ) -> tuple[dict[str, str], SecretMask]:
        fields = dict(request.fields)
        used = list(self._setup_fields_mask(request.platform.strip(), fields).forms)
        try:
            secrets = self._configuration.read_secret_values()
            for field_name, secret_name in request.secret_refs.items():
                if fields.get(field_name):
                    continue
                stored_value = (
                    self._configuration.resolve_secret_value(secret_name) or ""
                )
                if not stored_value:
                    stored_value = secrets.get(secret_name)
                if stored_value:
                    fields[field_name] = stored_value
                    used.append(stored_value)
        except Exception as error:
            raise SecretMaskedError(error, secret_mask(used)) from None
        resolved = {
            str(key): value
            for key, value in fields.items()
            if isinstance(key, str) and isinstance(value, str)
        }
        return resolved, secret_mask(
            (*used, *self._setup_fields_mask(request.platform.strip(), resolved).forms)
        )

    def _startup_args_from_gateway_fields(
        self,
        request: IMSetupRequest,
        fields: dict[str, str],
    ) -> dict[str, object]:
        platform = request.platform.strip()
        provider_spec = self._plugin_registry.require_gateway_spec(platform)
        contract = build_setup_contract(provider_spec)
        args: dict[str, object] = {
            "platform": platform,
            "name": request.name or "main",
        }
        missing = missing_required_im_fields(contract, fields=fields, secret_refs={})
        if missing:
            raise ValueError(
                "GatewaySetupCoordinator._startup_args_from_gateway_fields: "
                f"required gateway fields missing platform={request.platform!r} "
                f"missing={list(missing)!r} "
                f"required={list(required_im_field_keys(contract))!r}"
            )
        for field in contract.fields:
            value = fields.get(field.key)
            if value:
                args[field.key] = value
        if not request.enabled:
            raise ValueError(
                "GatewaySetupCoordinator._startup_args_from_gateway_fields: "
                "gateway is disabled"
            )
        # Construction-validation only: the normalized runtime config is
        # discarded because startup persistence writes the profile fields.
        persist_runtime_im_config(self._plugin_registry, platform, args)
        build_startup_im_adapter(
            self._plugin_registry,
            platform,
            args,
            # Construction-validation only: the adapter built here is discarded
            # without ever connecting, so its ingress queue is never used and
            # the config-default bounds are semantically irrelevant. Live
            # adapters are always built through IMRuntime, which threads the
            # operator-configured RuntimeConfig.ingress_queues.
            ingress_queues=IngressQueuesConfig(),
            public_base_url="https://setup.local",
        )
        return args
