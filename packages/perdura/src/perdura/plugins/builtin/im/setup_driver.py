"""The host-resident owner of every Agent-started provider setup session.

One driver owns, per session: the background login or credential work the
coordinator started, one watcher over the coordinator's existing push source,
and the pending Handle rounds that watcher completes. Submission, completion,
cancellation and Context release are the shared async Handle mechanisms; this
driver adds only the session bookkeeping.

Cancellation stops the driver that owns the session. A later Run reaches that
driver through the source Run's frozen contribution chain; a CodeRun's call,
which reads the Context's current configuration, reaches it among the drivers
the Context's views already acquired. When neither identifies an acquired
owner, a still-pending Handle stays pending.

A "round" is one wait with one clock. The challenge round -- submitted by
``begin`` and ``refresh`` -- completes when the session first needs a person
or ends. The settlement round -- submitted by ``IMSetupHandle.settle()`` --
completes when the session needs a follow-up browser confirmation or ends.
A session ending is a value the awaited Handle returns; only a cancel and a round bound
expiring are non-success outcomes.
"""

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.held_grant import HeldObservation, grant_held_resource
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import (
    IMSetupLifecycleSubmission,
    RunOwnedOperationPort,
    require_run_owned_operations,
)
from perdura.abi.execution.scope_write import (
    ContextPrincipal,
    ScopeArgument,
    ScopeJudgement,
    ScopeWriter,
    ScopeWriteRefusalCode,
    ScopeWriteRefused,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.verified_route import RefusalKind
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.gateway import (
    TERMINAL_IM_SETUP_SESSION_STATES,
    IMOperationPort,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.gateway_setup_rounds import (
    CHALLENGE_ROUND_TIMEOUT_SECONDS,
    SetupRoundKind,
    round_is_complete,
    settlement_round_timeout_seconds,
)
from perdura.abi.plugin.gateway_setup_state import im_setup_state_output
from perdura.abi.plugin.host_ports import (
    ContextExecutionRegistrarSource,
    FrozenExecutionRegistrarSource,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.im_setup_permission import im_setup_permission
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    parse_owner_scope,
)
from perdura.abi.plugin.secret_boundary import filled_arguments
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleIdentityKind,
    HandleOperationSubmission,
    IMSetupIdentity,
)
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.plugins.builtin.im.execution_provider import IMExecutionContext
from perdura.plugins.tool.handle_completion_tasks import (
    CompletionSettlement,
    HandleCompletionTasks,
)
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from returns.result import Failure

_OPERATION_ID_BYTES = 6


class SetupCancellationOwnerUnavailable(RuntimeError):
    """A pending setup session has no acquired owner on its source chain.

    The canonical Handle stays pending. This refusal is not a cancellation.
    """


class SetupSessionIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: str = Field(min_length=1)


class SetupCancelIntent(SetupSessionIntent):
    operation_id: OperationId


class SetupSettlementIntent(SetupSessionIntent):
    after_operation_id: OperationId | None = None


class SetupRefreshWire(SetupSessionIntent):
    """Refresh tool wire. ``platform`` is checked, then dropped."""

    platform: StrictStr = Field(min_length=1)


class SetupHandleWire(SetupCancelIntent):
    """Settle and cancel wire emitted by ``identity_data()``.

    ``platform`` and ``name`` are checked against the live session and the
    recorded Handle, then dropped. The retained intent stays session identity.
    """

    platform: StrictStr = Field(min_length=1)
    name: StrictStr = Field(min_length=1)


@dataclass
class _Round:
    """One submitted wait over one session."""

    operation_id: OperationId
    identity: IMSetupIdentity
    operation: str
    kind: SetupRoundKind
    context_id: ContextId
    run_id: RunId | None
    operations: RunOwnedOperationPort
    bound: asyncio.Task[None] | None = None
    after_operation_id: OperationId | None = None

    def is_complete(self, status: IMSetupSessionStatus) -> bool:
        challenge = status.browser_challenge
        new_browser_challenge = False
        if (
            self.after_operation_id is not None
            and challenge is not None
            and challenge.is_follow_up
        ):
            previous = self.operations.handle_operation_record(self.after_operation_id)
            value = (
                previous.result.value
                if previous is not None and previous.result is not None
                else None
            )
            artifacts = value.get("artifacts") if isinstance(value, dict) else None
            new_browser_challenge = (
                not isinstance(value, dict)
                or value.get("recovery_code") != status.recovery_code
                or not isinstance(artifacts, dict)
                or artifacts.get("user_code") != challenge.user_code
            )
        return round_is_complete(
            self.kind, status.state, new_browser_challenge=new_browser_challenge
        )


@dataclass
class _Session:
    """Everything this driver owns for one Agent-started setup session."""

    session_id: str
    context_id: ContextId
    run_id: RunId | None
    operations: IMOperationPort
    lifecycle_operation_id: OperationId
    lifecycle_operations: RunOwnedOperationPort
    rounds: dict[OperationId, _Round] = field(default_factory=dict)
    watcher: asyncio.Task[None] | None = None
    lifecycle_bound: asyncio.Task[None] | None = None

    @property
    def work_key(self) -> OperationId:
        """What the shared completion bookkeeping files this session's work as.

        A setup session outlives the round that started it: the login stays
        open between the challenge completing and the settlement round being
        submitted. Its closer is therefore recorded once per session, not once
        per round, so a round completing never leaves the login unowned.
        """

        return OperationId(
            f"handle:im-setup-session:{self.context_id}:{self.session_id}"
        )


class IMSetupDriver:
    """Own each Agent-started setup session and the Handle rounds over it."""

    def __init__(self) -> None:
        self._completions = HandleCompletionTasks()
        self._sessions: dict[str, _Session] = {}

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        # Structural session ownership and the current object resolver both
        # precede reservation, lifecycle admission and provider work. Begin,
        # refresh and settle commit runtime state and return a Handle whose
        # provider work runs later, so the Step is their only bound.
        return (
            kernel_op(
                IMOperation.SETUP_BEGIN.value,
                cls.setup_begin,
                prepare=KernelPreparationBinding(cls.prepare_begin, owner_type=cls),
                module=IM_MODULE_ROOT,
                ceiling=SyscallCeiling.LOCAL,
                # The operator Context holds no `comms` setup, so no Agent reaches
                # Instance scope through this operation.
                scope_argument=ScopeArgument(
                    judged=ScopeJudgement.IDENTITY,
                    tool="setup.begin",
                    called_as=f"{IM_MODULE_ROOT}.<provider>.setup.begin",
                ),
            ),
            kernel_op(
                IMOperation.SETUP_REFRESH.value,
                cls.setup_refresh,
                prepare=KernelPreparationBinding(cls.prepare_refresh, owner_type=cls),
                module=IM_MODULE_ROOT,
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                IMOperation.SETUP_SETTLE.value,
                cls.setup_settle,
                prepare=KernelPreparationBinding(cls.prepare_settle, owner_type=cls),
                module=IM_MODULE_ROOT,
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                IMOperation.SETUP_CANCEL.value,
                cls.setup_cancel,
                prepare=KernelPreparationBinding(cls.prepare_cancel, owner_type=cls),
                module=IM_MODULE_ROOT,
                ceiling=SyscallCeiling.EXTERNAL,
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        await self._completions.release_context(context_id)

    async def shutdown(self) -> None:
        for session_id in tuple(self._sessions):
            await self._release_session(session_id)
        await self._completions.shutdown()

    async def _release_session(self, session_id: str) -> None:
        """Let go of one session as its Host or Context stops.

        A setup code started stays open while its Context does: its records
        wait for the next start of the Context, which ends them. Every other
        session is cancelled.
        """

        session = self._sessions.get(session_id)
        if session is None:
            return
        try:
            outlives = await session.lifecycle_operations.im_setup_outlives_release()
        except Exception as error:
            # The Context is already going; its stop settles what is left.
            logger.warning(
                "IM setup release could not read its Context; session_id={} "
                "exception_type={}",
                session_id,
                type(error).__name__,
            )
            outlives = False
        if not outlives:
            await self._stop_session(session_id, outcome=OperationOutcome.CANCELLED)
            return
        watcher = session.watcher
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.wait({watcher})
        try:
            await session.operations.cancel_setup_session_and_wait(session_id)
        except Exception as error:
            logger.warning(
                "Failed to stop IM setup provider worker; session_id={} "
                "exception_type={}",
                session_id,
                type(error).__name__,
            )
        self._forget(session)

    # ── Kernel operations ────────────────────────────────────────────────────

    def _require_session_owner(self, session_id: str, ctx: StepKernelCtx) -> None:
        # The canonical request owner is the authority. Absence is not this
        # Context, and the caller's identity is only the value being matched.
        try:
            owner = _im_operations(ctx).get_setup_session_owner(session_id)
        except ValueError as error:
            raise PermissionError(
                "IM setup session is not held by this Context"
            ) from error
        granted = grant_held_resource(
            str(ctx.context_id),
            HeldObservation(
                owner_context_id=owner.owner_id
                if owner.scope is OwnerScopeKind.CONTEXT
                else None,
                resource=owner,
            ),
        )
        if isinstance(granted, Failure):
            raise PermissionError("IM setup session is not held by this Context")

    async def prepare_begin(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        target = arguments.get("context_id")
        if target is not None and target != str(ctx.context_id):
            raise PermissionError("Agent IM setup cannot target another Context")
        owner = _setup_owner(arguments, ctx)
        if owner != IMProfileOwner.context(ctx.context_id):
            # ScopeWriteRefused is the policy refusal for this declared identity
            # scope. PermissionError would surface as an external kernel refusal.
            if _setup_owner_scope(arguments) is OwnerScopeKind.INSTANCE:
                raise ScopeWriteRefused(
                    code=ScopeWriteRefusalCode.BEYOND_IDENTITY,
                    operation=f"{IM_MODULE_ROOT}.setup.begin",
                    scope=OwnerScopeKind.INSTANCE,
                    caller=ContextPrincipal(context_id=ContextId(str(ctx.context_id))),
                    writable_by=(ScopeWriter.OPERATOR,),
                )
            raise PermissionError(
                "Agent IM setup requires a profile owned by its own Context"
            )
        request = IMSetupSessionStartRequest(
            platform=_required_text(
                arguments, "platform", IMOperation.SETUP_BEGIN.value
            ),
            name=str(arguments.get("name") or "main").strip() or "main",
            owner=owner,
            fields=_fields(arguments),
            force_new_login=bool(arguments.get("force_new_login", False)),
        )
        permission = im_setup_permission(
            ctx.instance_id,
            ctx.context_id,
            platform=request.platform,
            name=request.name,
        )
        return PreparedEffect(
            provider_input=request,
            _execute=self.setup_begin,
            requirements=(permission,),
            ownership=(permission,),
        )

    async def prepare_refresh(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        parsed = _exact_wire(arguments, SetupSessionIntent, SetupRefreshWire)
        if isinstance(parsed, SetupRefreshWire):
            session_id = parsed.session_id
            platform: str | None = parsed.platform
        elif isinstance(parsed, SetupSessionIntent):
            session_id = parsed.session_id
            platform = None
        else:
            raise TypeError("IM setup wire did not match a declared exact model")
        self._require_session_owner(session_id, ctx)
        if platform is not None:
            _require_live_session_identity(
                ctx,
                session_id=session_id,
                platform=platform,
                name=None,
                mismatch="IM setup refresh does not match its canonical session",
            )
        intent = SetupSessionIntent(session_id=session_id)
        permission = im_setup_permission(
            ctx.instance_id,
            ctx.context_id,
            platform="",
            name="",
            session_id=intent.session_id,
        )
        return PreparedEffect(
            provider_input=intent,
            _execute=self.setup_refresh,
            requirements=(permission,),
            ownership=(permission,),
        )

    async def prepare_settle(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        parsed = _exact_wire(arguments, SetupSessionIntent, SetupHandleWire)
        if isinstance(parsed, SetupHandleWire):
            session_id = parsed.session_id
        elif isinstance(parsed, SetupSessionIntent):
            session_id = parsed.session_id
        else:
            raise TypeError("IM setup wire did not match a declared exact model")
        self._require_session_owner(session_id, ctx)
        if isinstance(parsed, SetupHandleWire):
            _require_live_session_identity(
                ctx,
                session_id=session_id,
                platform=parsed.platform,
                name=parsed.name,
                mismatch=("IM setup settlement does not match its exact owned Handle"),
            )
            _require_recorded_handle_identity(
                ctx,
                operation_id=parsed.operation_id,
                session_id=session_id,
                platform=parsed.platform,
                name=parsed.name,
                mismatch=("IM setup settlement does not match its exact owned Handle"),
            )
        intent = SetupSettlementIntent(
            session_id=session_id,
            after_operation_id=parsed.operation_id
            if isinstance(parsed, SetupHandleWire)
            else None,
        )
        permission = im_setup_permission(
            ctx.instance_id,
            ctx.context_id,
            platform="",
            name="",
            session_id=intent.session_id,
        )
        return PreparedEffect(
            provider_input=intent,
            _execute=self.setup_settle,
            requirements=(permission,),
            ownership=(permission,),
        )

    async def prepare_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        parsed = _exact_wire(arguments, SetupCancelIntent, SetupHandleWire)
        if not isinstance(parsed, SetupCancelIntent):
            raise TypeError("IM setup wire did not match a declared exact model")
        intent = SetupCancelIntent(
            session_id=parsed.session_id, operation_id=parsed.operation_id
        )
        record = _owned_operation_record(ctx, intent.operation_id)
        recorded_arguments = record.request.arguments
        if not isinstance(recorded_arguments, dict):
            raise PermissionError("IM setup Handle has no canonical identity")
        identity = recorded_arguments.get("identity")
        identity_mismatch = not isinstance(identity, dict) or (
            identity.get("session_id") != intent.session_id
        )
        if isinstance(parsed, SetupHandleWire) and isinstance(identity, dict):
            identity_mismatch = identity_mismatch or (
                identity.get("kind") != HandleIdentityKind.IM_SETUP
                or identity.get("platform") != parsed.platform
                or identity.get("name") != parsed.name
            )
        if identity_mismatch:
            raise PermissionError(
                "IM setup cancellation does not match its exact owned Handle"
            )
        if isinstance(parsed, SetupHandleWire):
            self._require_session_owner(intent.session_id, ctx)
            _require_live_session_identity(
                ctx,
                session_id=intent.session_id,
                platform=parsed.platform,
                name=parsed.name,
                mismatch=(
                    "IM setup cancellation does not match its exact owned Handle"
                ),
            )
        permission = im_setup_permission(
            ctx.instance_id,
            ctx.context_id,
            platform="",
            name="",
            session_id=intent.session_id,
        )
        return PreparedEffect(
            provider_input=intent,
            _execute=self.setup_cancel,
            requirements=(permission,),
            ownership=(permission,),
        )

    async def setup_begin(
        self,
        request: IMSetupSessionStartRequest,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        """Open one session, start its background work, and return its Handle."""

        operations = _im_operations(ctx)
        if request.owner != IMProfileOwner.context(ctx.context_id):
            raise PermissionError(
                "Agent IM setup requires a profile owned by its own Context"
            )
        filled = filled_arguments()
        if filled is not None:
            request = request.model_copy(update={"fields": _fields(filled)})
        status = await operations.reserve_setup_session(
            request,
            owner_private_root=str(ctx.private_root),
        )
        return await self._own_challenge_round(
            status,
            ctx,
            operations=operations,
            operation=IMOperation.SETUP_BEGIN.value,
            start_provider=lambda lifecycle_id: operations.start_setup_session(
                status.session_id,
                lifecycle_id,
                owner_private_root=str(ctx.private_root),
            ),
        )

    async def setup_refresh(
        self,
        intent: SetupSessionIntent,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        """Start a new challenge on one session and return its Handle."""

        session_id = intent.session_id
        self._require_session_owner(session_id, ctx)
        operations = _im_operations(ctx)
        current = operations.get_setup_session(session_id)
        existing = self._sessions.get(session_id)
        if (
            existing is not None
            and existing.context_id == ctx.context_id
            and current.state in TERMINAL_IM_SETUP_SESSION_STATES
            and existing.watcher is not None
            and not existing.watcher.done()
        ):
            await existing.watcher
        owner = IMProfileOwner.context(ctx.context_id)
        status = await operations.reserve_setup_refresh(
            session_id,
            owner,
            owner_private_root=str(ctx.private_root),
        )
        return await self._own_challenge_round(
            status,
            ctx,
            operations=operations,
            operation=IMOperation.SETUP_REFRESH.value,
            start_provider=lambda lifecycle_id: operations.start_setup_refresh(
                session_id,
                lifecycle_id,
                owner_private_root=str(ctx.private_root),
            ),
        )

    async def setup_settle(
        self,
        intent: SetupSettlementIntent,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        """Submit the wait for a follow-up browser challenge or final state."""

        session_id = intent.session_id
        self._require_session_owner(session_id, ctx)
        operations = _im_operations(ctx)
        status = operations.get_setup_session(session_id)
        if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
            return await self._settle_ended_session(status, ctx)
        return await self._own_settlement_round(
            status,
            ctx,
            operations=operations,
            after_operation_id=intent.after_operation_id,
        )

    async def _settle_ended_session(
        self, status: IMSetupSessionStatus, ctx: StepKernelCtx
    ) -> JsonObject:
        """Answer a settle on an ended session with a Handle already holding it.

        The wait this operation names is over, so the Handle's own result is
        the session's final state, committed at once.
        """

        identity = IMSetupIdentity(
            session_id=status.session_id,
            platform=status.platform,
            name=status.name,
        )
        operation_id = OperationId(
            f"handle:im-setup:{ctx.context_id}:{secrets.token_hex(_OPERATION_ID_BYTES)}"
        )
        run_operations = require_run_owned_operations(ctx)
        await run_operations.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation=IMOperation.SETUP_SETTLE.value,
                timeout_seconds=settlement_round_timeout_seconds(
                    status.expire_at, now=time.time()
                ),
            )
        )
        self._schedule_round_result(
            _Round(
                operation_id=operation_id,
                identity=identity,
                operation=IMOperation.SETUP_SETTLE.value,
                kind=SetupRoundKind.SETTLEMENT,
                context_id=ctx.context_id,
                run_id=ctx.run_id,
                operations=run_operations,
            ),
            status,
        )
        return {
            "operation_id": str(operation_id),
            "session_id": status.session_id,
            "platform": status.platform,
            "name": status.name,
        }

    async def setup_cancel(
        self,
        intent: SetupCancelIntent,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        """Stop the Context's own onboarding session."""

        operation_id = intent.operation_id
        session_id = intent.session_id
        record = _owned_operation_record(ctx, operation_id)
        if record.result is not None or record.error is not None:
            return {"ok": True, "cancelled": False, "session_id": session_id}
        recorded_arguments = validate_json_object_projection(
            record.request.arguments,
            location="im.IMSetupDriver.setup_cancel owned operation arguments",
        )
        identity = recorded_arguments.get("identity")
        if not isinstance(identity, dict) or identity.get("session_id") != session_id:
            raise PermissionError(
                "IM setup cancellation does not match its exact owned Handle"
            )
        if record.phase is OperationPhase.SETTLED:
            return {"ok": True, "cancelled": False, "session_id": session_id}
        await self._stop_pending_session(session_id, ctx, record)
        return {"ok": True, "cancelled": True, "session_id": session_id}

    async def _stop_pending_session(
        self, session_id: str, ctx: StepKernelCtx, record: OperationRecord
    ) -> None:
        owner = self._pending_session_owner(session_id, ctx, record)
        if owner is None:
            raise SetupCancellationOwnerUnavailable(
                "IM setup cancellation owner is unavailable; "
                f"session_id={session_id!r} operation_id={record.operation_id!r}"
            )
        await owner._stop_session(session_id, outcome=OperationOutcome.CANCELLED)

    def _pending_session_owner(
        self, session_id: str, ctx: StepKernelCtx, record: OperationRecord
    ) -> "IMSetupDriver | None":
        if _context_session(self, session_id, ctx.context_id) is not None:
            return self
        operations = require_run_owned_operations(ctx)
        source_run_id = record.run_id
        if source_run_id is None:
            # A CodeRun's call reads the configuration current when it is
            # made, so the session may be held by an earlier view's driver.
            if not isinstance(operations, ContextExecutionRegistrarSource):
                return None
            return next(
                (
                    registrar
                    for registrar in operations.acquired_execution_registrars(
                        IMOperation.SETUP_CANCEL.value
                    )
                    if isinstance(registrar, IMSetupDriver)
                    and _context_session(registrar, session_id, ctx.context_id)
                    is not None
                ),
                None,
            )
        if not isinstance(operations, FrozenExecutionRegistrarSource):
            return None
        registrar = operations.resolve_frozen_execution_registrar(
            source_run_id, IMOperation.SETUP_CANCEL.value
        )
        if not isinstance(registrar, IMSetupDriver):
            return None
        if _context_session(registrar, session_id, ctx.context_id) is None:
            return None
        return registrar

    # ── Session ownership ────────────────────────────────────────────────────

    async def _own_challenge_round(
        self,
        status: IMSetupSessionStatus,
        ctx: StepKernelCtx,
        *,
        operations: IMOperationPort,
        operation: str,
        start_provider: Callable[[OperationId], Awaitable[IMSetupSessionStatus]],
    ) -> JsonObject:
        """Admit a lifecycle and its first wait before starting provider work.

        Reservation is inert. The lifecycle Operation and initial challenge
        Handle are committed before the provider callback may perform I/O.
        """

        identity = IMSetupIdentity(
            session_id=status.session_id,
            platform=status.platform,
            name=status.name,
        )
        context_id = ctx.context_id
        run_id = ctx.run_id
        operation_id = OperationId(
            f"handle:im-setup:{context_id}:{secrets.token_hex(_OPERATION_ID_BYTES)}"
        )
        lifecycle_operation_id = OperationId(
            f"im-setup-lifecycle:{context_id}:{secrets.token_hex(_OPERATION_ID_BYTES)}"
        )
        timeout_seconds = CHALLENGE_ROUND_TIMEOUT_SECONDS
        existing_session = self._sessions.get(status.session_id)
        if existing_session is not None and existing_session.context_id != context_id:
            raise ValueError("IM setup session belongs to another Context")
        run_operations = require_run_owned_operations(ctx)
        try:
            await run_operations.submit_im_setup_lifecycle(
                IMSetupLifecycleSubmission(
                    operation_id=lifecycle_operation_id,
                    session_id=status.session_id,
                    platform=status.platform,
                    name=status.name,
                )
            )
            await run_operations.submit_handle_operation(
                HandleOperationSubmission(
                    operation_id=operation_id,
                    identity=identity,
                    operation=operation,
                    timeout_seconds=timeout_seconds,
                )
            )
        except BaseException as error:
            try:
                await operations.cancel_setup_session_and_wait(status.session_id)
            except Exception as cleanup_error:
                logger.warning(
                    "Failed to cancel a refused IM setup reservation; "
                    "session_id={} exception_type={}",
                    status.session_id,
                    type(cleanup_error).__name__,
                )
            try:
                await _settle_lifecycle_failure(
                    run_operations,
                    lifecycle_operation_id,
                    OperationOutcome.CANCELLED,
                    error,
                )
            except Exception as cleanup_error:
                logger.warning(
                    "Failed to settle a refused IM setup lifecycle; "
                    "operation_id={} exception_type={}",
                    lifecycle_operation_id,
                    type(cleanup_error).__name__,
                )
            raise
        session = self._sessions.get(status.session_id)
        if session is None:
            session = _Session(
                session_id=status.session_id,
                context_id=context_id,
                run_id=run_id,
                operations=operations,
                lifecycle_operation_id=lifecycle_operation_id,
                lifecycle_operations=run_operations,
            )
            self._sessions[status.session_id] = session
        if session.context_id != context_id:
            raise ValueError("IM setup session belongs to another Context")
        submitted = _Round(
            operation_id=operation_id,
            identity=identity,
            operation=operation,
            kind=SetupRoundKind.CHALLENGE,
            context_id=context_id,
            run_id=run_id,
            operations=run_operations,
        )
        session.rounds[operation_id] = submitted
        submitted.bound = asyncio.create_task(
            self._bound(session, submitted, timeout_seconds),
            name=f"im-setup-bound:{operation_id}",
        )
        # The Context release and explicit Handle cancellation share one closer.
        closer = _session_closer(self, status.session_id)
        self._completions.register_context_work(
            session.work_key, context_id=context_id, run_id=run_id, close=closer
        )
        self._ensure_watcher(session)
        try:
            await start_provider(lifecycle_operation_id)
        except BaseException as error:
            await self._stop_session(
                status.session_id,
                outcome=OperationOutcome.FAILED,
                lifecycle_outcome=OperationOutcome.FAILED,
                lifecycle_error=error,
            )
            raise
        return {
            "operation_id": str(operation_id),
            "session_id": status.session_id,
            "platform": status.platform,
            "name": status.name,
        }

    async def _own_settlement_round(
        self,
        status: IMSetupSessionStatus,
        ctx: StepKernelCtx,
        *,
        operations: IMOperationPort,
        after_operation_id: OperationId | None,
    ) -> JsonObject:
        """Add the next wait to an already admitted lifecycle."""

        live = self._sessions.get(status.session_id)
        granted = grant_held_resource(
            str(ctx.context_id),
            HeldObservation(
                owner_context_id=live.context_id
                if live is not None
                else str(ctx.context_id),
                resource=live,
            ),
        )
        if isinstance(granted, Failure):
            if granted.failure().kind is RefusalKind.RESOURCE_CLOSED:
                raise ResourceClosed(
                    resource="im_setup_session",
                    identity={"session_id": status.session_id},
                )
            raise PermissionError(
                "IM setup settle requires this Context's live session"
            )
        session = granted.unwrap().resource
        if not isinstance(session, _Session):
            raise TypeError("A held IM setup session is a _Session")
        identity = IMSetupIdentity(
            session_id=status.session_id,
            platform=status.platform,
            name=status.name,
        )
        operation_id = OperationId(
            f"handle:im-setup:{ctx.context_id}:{secrets.token_hex(_OPERATION_ID_BYTES)}"
        )
        timeout_seconds = settlement_round_timeout_seconds(
            status.expire_at, now=time.time()
        )
        run_operations = require_run_owned_operations(ctx)
        await run_operations.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation=IMOperation.SETUP_SETTLE.value,
                timeout_seconds=timeout_seconds,
            )
        )
        round_ = _Round(
            operation_id=operation_id,
            identity=identity,
            operation=IMOperation.SETUP_SETTLE.value,
            kind=SetupRoundKind.SETTLEMENT,
            context_id=ctx.context_id,
            run_id=ctx.run_id,
            operations=run_operations,
            after_operation_id=after_operation_id,
        )
        latest = operations.get_setup_session(session.session_id)
        if round_.is_complete(latest):
            self._schedule_round_result(round_, latest)
        else:
            session.rounds[operation_id] = round_
            round_.bound = asyncio.create_task(
                self._bound(session, round_, timeout_seconds),
                name=f"im-setup-bound:{operation_id}",
            )
            self._ensure_watcher(session)
        return {
            "operation_id": str(operation_id),
            "session_id": status.session_id,
            "platform": status.platform,
            "name": status.name,
        }

    def _ensure_watcher(self, session: _Session) -> None:
        if session.watcher is not None and not session.watcher.done():
            return
        session.watcher = asyncio.create_task(
            self._watch(session),
            name=f"im-setup-watch:{session.session_id}",
        )

    async def _watch(self, session: _Session) -> None:
        """Complete each pending round from the session's own status stream."""

        try:
            async for status in session.operations.watch_setup_session(
                session.session_id
            ):
                challenge = status.browser_challenge
                if status.state in {
                    IMSetupSessionState.WAITING_FOR_SCAN,
                    IMSetupSessionState.WAITING_FOR_USER_INPUT,
                    IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION,
                } and (
                    session.lifecycle_bound is None
                    or (challenge is not None and challenge.is_follow_up)
                ):
                    if session.lifecycle_bound is not None:
                        session.lifecycle_bound.cancel()
                    timeout = settlement_round_timeout_seconds(
                        status.expire_at, now=time.time()
                    )
                    session.lifecycle_bound = asyncio.create_task(
                        self._bound_lifecycle(session, timeout),
                        name=f"im-setup-lifecycle-bound:{session.lifecycle_operation_id}",
                    )
                for round_ in tuple(session.rounds.values()):
                    if round_.is_complete(status):
                        self._commit_result(session, round_, status)
                if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
                    await self._settle_for_status(session, status)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._stop_session(
                session.session_id,
                outcome=OperationOutcome.FAILED,
                lifecycle_outcome=OperationOutcome.FAILED,
                lifecycle_error=error,
                round_code="im_setup_watch_failed",
            )
        finally:
            if not session.rounds:
                self._forget(session)

    async def _bound(
        self,
        session: _Session,
        round_: _Round,
        timeout_seconds: float,
    ) -> None:
        """Time one round out, and end the session it was waiting on."""

        await asyncio.sleep(timeout_seconds)
        if round_.operation_id not in session.rounds:
            return
        self._commit_error(
            session,
            round_,
            outcome=OperationOutcome.TIMED_OUT,
            category=SyscallErrorCategory.TIMEOUT,
            code="im_setup_round_timed_out",
            summary=(
                "Setup session round ran out of time after "
                f"{timeout_seconds:.0f}s; the session was cancelled."
            ),
        )
        # Only this round ran out of time. Any other round of the same session
        # is ended by the cancellation this expiry causes, not by a bound of
        # its own, so it is committed as the cancellation it actually is.
        await self._stop_session(
            session.session_id,
            outcome=OperationOutcome.CANCELLED,
            lifecycle_outcome=OperationOutcome.TIMED_OUT,
            lifecycle_error=TimeoutError("IM setup challenge did not arrive"),
        )

    async def _bound_lifecycle(
        self,
        session: _Session,
        timeout_seconds: float,
    ) -> None:
        await asyncio.sleep(timeout_seconds)
        record = session.lifecycle_operations.handle_operation_record(
            session.lifecycle_operation_id
        )
        if record is None or record.phase is OperationPhase.SETTLED:
            return
        await self._stop_session(
            session.session_id,
            outcome=OperationOutcome.CANCELLED,
            lifecycle_outcome=OperationOutcome.TIMED_OUT,
            lifecycle_error=TimeoutError(
                "IM setup provider phase exceeded its admitted deadline"
            ),
        )

    async def _settle_for_status(
        self,
        session: _Session,
        status: IMSetupSessionStatus,
    ) -> None:
        if status.state is IMSetupSessionState.EXPIRED:
            outcome = OperationOutcome.TIMED_OUT
        elif status.state is IMSetupSessionState.CANCELLED:
            outcome = OperationOutcome.CANCELLED
        else:
            outcome = OperationOutcome.FAILED
        await _settle_lifecycle_failure(
            session.lifecycle_operations,
            session.lifecycle_operation_id,
            outcome,
            RuntimeError(
                f"IM setup session ended as {status.state.value}: {status.message}"
            ),
        )

    def _commit_result(
        self,
        session: _Session,
        round_: _Round,
        status: IMSetupSessionStatus,
    ) -> None:
        self._forget_round(session, round_)
        self._schedule_round_result(round_, status)

    def _schedule_round_result(
        self, round_: _Round, status: IMSetupSessionStatus
    ) -> None:
        value = im_setup_state_output(status)
        self._completions.schedule(
            round_.operation_id,
            lambda: round_.operations.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=round_.operation_id,
                    identity=round_.identity,
                    operation=round_.operation,
                    status=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=value),
                )
            ),
            context_id=round_.context_id,
            run_id=round_.run_id,
            settlement=CompletionSettlement(
                operations=round_.operations,
                identity=round_.identity,
                operation=round_.operation,
            ),
        )

    def _commit_error(
        self,
        session: _Session,
        round_: _Round,
        *,
        outcome: OperationOutcome,
        category: SyscallErrorCategory,
        code: str,
        summary: str,
    ) -> None:
        self._forget_round(session, round_)
        error = SyscallError(
            category=category,
            code=SyscallErrorCode(code),
            developer=DeveloperDiagnostic(summary=summary),
            agent_sentence=stated_text_sentence(
                None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
            ),
            details={
                "session_id": round_.identity.session_id,
                "platform": round_.identity.platform,
                "name": round_.identity.name,
            },
        )
        self._completions.schedule(
            round_.operation_id,
            lambda: round_.operations.complete_handle_operation(
                HandleCompletionWithError(
                    operation_id=round_.operation_id,
                    identity=round_.identity,
                    operation=round_.operation,
                    status=outcome,
                    error=error,
                )
            ),
            context_id=round_.context_id,
            run_id=round_.run_id,
            settlement=CompletionSettlement(
                operations=round_.operations,
                identity=round_.identity,
                operation=round_.operation,
            ),
        )

    def _forget(self, session: _Session) -> None:
        """Stop tracking one session and the work it no longer owns."""

        self._sessions.pop(session.session_id, None)
        lifecycle_bound = session.lifecycle_bound
        if (
            lifecycle_bound is not None
            and not lifecycle_bound.done()
            and lifecycle_bound is not asyncio.current_task()
        ):
            lifecycle_bound.cancel()
        self._completions.forget_work(session.work_key, context_id=session.context_id)

    @staticmethod
    def _forget_round(session: _Session, round_: _Round) -> None:
        session.rounds.pop(round_.operation_id, None)
        bound = round_.bound
        current = asyncio.current_task()
        if bound is not None and not bound.done() and bound is not current:
            bound.cancel()

    async def _stop_session(
        self,
        session_id: str,
        *,
        outcome: OperationOutcome,
        lifecycle_outcome: OperationOutcome | None = None,
        lifecycle_error: BaseException | None = None,
        round_code: str = "im_setup_cancelled",
    ) -> None:
        """Cancel one session's work and settle every round it still owes.

        The watcher stops first, on purpose: an explicit cancel owes its rounds
        ``outcome``, and a watcher still reading the stream would otherwise see
        the ``cancelled`` state this call is about to commit and report it as
        an ordinary value instead.
        """

        session = self._sessions.get(session_id)
        if session is None:
            return
        watcher = session.watcher
        current = asyncio.current_task()
        if session.lifecycle_bound is current:
            # The watcher forgets an unrounded session in its ``finally``.
            # When the lifecycle bound is the caller, that cleanup must not
            # cancel the very task that is settling the admitted lifecycle.
            session.lifecycle_bound = None
        if watcher is not None and not watcher.done() and watcher is not current:
            watcher.cancel()
            await asyncio.wait({watcher})
        try:
            await _settle_lifecycle_failure(
                session.lifecycle_operations,
                session.lifecycle_operation_id,
                lifecycle_outcome or outcome,
                lifecycle_error or RuntimeError("IM setup session was stopped"),
            )
        except Exception as error:
            # The persisted lifecycle remains fail-closed; observer recovery
            # records OUTCOME_UNKNOWN if the owner Context is already going.
            logger.warning(
                "Failed to settle IM setup lifecycle during stop; "
                "session_id={} exception_type={}",
                session_id,
                type(error).__name__,
            )
        try:
            await session.operations.cancel_setup_session_and_wait(session_id)
        except ValueError:
            # The registry no longer holds this session; nothing is running,
            # and the rounds below are still owed their outcome.
            pass
        except Exception as error:
            logger.warning(
                "Failed to stop IM setup provider worker; session_id={} "
                "exception_type={}",
                session_id,
                type(error).__name__,
            )
        self._forget(session)
        for round_ in tuple(session.rounds.values()):
            self._commit_error(
                session,
                round_,
                outcome=outcome,
                category=SyscallErrorCategory.EXTERNAL,
                code=round_code,
                summary=(
                    "Setup session was cancelled."
                    if outcome is OperationOutcome.CANCELLED
                    else f"Setup session ended with {outcome.value}."
                ),
            )


def _context_session(
    driver: IMSetupDriver, session_id: str, context_id: ContextId
) -> _Session | None:
    session = driver._sessions.get(session_id)
    if session is None or session.context_id != context_id:
        return None
    return session


def _session_closer(
    driver: IMSetupDriver,
    session_id: str,
) -> Callable[[], Awaitable[None]]:
    async def close() -> None:
        await driver._release_session(session_id)

    return close


async def _settle_lifecycle_failure(
    operations: RunOwnedOperationPort,
    operation_id: OperationId,
    outcome: OperationOutcome,
    error: BaseException,
) -> None:
    if outcome is OperationOutcome.SUCCEEDED:
        raise ValueError("IM setup success must commit with its profile command")
    category = (
        SyscallErrorCategory.TIMEOUT
        if outcome is OperationOutcome.TIMED_OUT
        else SyscallErrorCategory.EXTERNAL
    )
    await operations.settle_im_setup_lifecycle(
        operation_id,
        outcome=outcome,
        error=SyscallError(
            category=category,
            code=SyscallErrorCode(f"im_setup_lifecycle_{outcome.value}"),
            developer=DeveloperDiagnostic(
                summary="IM setup did not commit its verified profile."
            ),
            agent_sentence=stated_text_sentence(
                None,
                "IM setup did not commit its verified profile.",
                FailureClause.DID_NOT_COMPLETE,
                subject="This call",
            ),
            details={"exception_type": type(error).__name__},
        ),
    )


def _im_operations(ctx: StepKernelCtx) -> IMOperationPort:
    if isinstance(ctx, IMExecutionContext):
        return ctx.im_operations
    raise RuntimeError(
        "IMSetupDriver requires the im_operations Step capability; "
        f"context_type={type(ctx).__qualname__!r}"
    )


def _exact_wire(arguments: JsonObject, *models: type[BaseModel]) -> BaseModel:
    """Validate the one model whose fields are exactly the argument keys.

    A partial or mixed shape validates as the fullest model, so extra keys
    stay forbidden and missing keys stay missing.
    """

    keys = set(arguments)
    matched = [model for model in models if set(model.model_fields) == keys]
    if len(matched) == 1:
        return matched[0].model_validate(arguments)
    fullest = max(models, key=lambda model: len(model.model_fields))
    return fullest.model_validate(arguments)


def _require_live_session_identity(
    ctx: StepKernelCtx,
    *,
    session_id: str,
    platform: str,
    name: str | None,
    mismatch: str,
) -> None:
    status = _im_operations(ctx).get_setup_session(session_id)
    if status.platform != platform or (name is not None and status.name != name):
        raise PermissionError(mismatch)


def _require_recorded_handle_identity(
    ctx: StepKernelCtx,
    *,
    operation_id: OperationId,
    session_id: str,
    platform: str,
    name: str,
    mismatch: str,
) -> None:
    record = _owned_operation_record(ctx, operation_id, action="settlement")
    recorded_arguments = record.request.arguments
    identity = (
        recorded_arguments.get("identity")
        if isinstance(recorded_arguments, dict)
        else None
    )
    if (
        not isinstance(identity, dict)
        or identity.get("kind") != HandleIdentityKind.IM_SETUP
        or identity.get("session_id") != session_id
        or identity.get("platform") != platform
        or identity.get("name") != name
    ):
        raise PermissionError(mismatch)


def _owned_operation_record(
    ctx: StepKernelCtx,
    operation_id: OperationId,
    *,
    action: str = "cancellation",
) -> OperationRecord:
    record = require_run_owned_operations(ctx).handle_operation_record(operation_id)
    if record is None or record.context_id != ctx.context_id:
        raise RuntimeError(
            f"IM setup {action} operation access denied for this Context"
        )
    return record


def _required_text(payload: JsonObject, field_name: str, operation: str) -> str:
    value = str(payload.get(field_name) or "").strip()
    if value:
        return value
    raise ValueError(f"{operation}: {field_name} must be a non-empty string")


def _fields(payload: JsonObject) -> JsonObject:
    raw = payload.get("fields", {})
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items()}
    raise TypeError(
        f"{IMOperation.SETUP_BEGIN.value}: fields must be an object; "
        f"type={type(raw).__name__}"
    )


def _setup_owner(payload: JsonObject, ctx: StepKernelCtx) -> IMProfileOwner:
    owner_scope = _setup_owner_scope(payload)
    if owner_scope is OwnerScopeKind.INSTANCE:
        return IMProfileOwner.instance()
    if owner_scope is OwnerScopeKind.CONTEXT:
        return IMProfileOwner.context(ctx.context_id)
    raise ValueError("IM setup requires explicit Context or Instance ownership")


def _setup_owner_scope(payload: JsonObject) -> OwnerScopeKind:
    operation = IMOperation.SETUP_BEGIN.value
    raw_scope = payload.get("scope")
    fields = payload.get("fields")
    if isinstance(fields, dict) and "scope" in fields:
        raise ValueError(
            f"{operation}: fields.scope is not accepted; "
            "scope must be provided at the top level"
        )
    if raw_scope is None:
        raise ValueError(
            f"{operation}: scope is required at the top level; actual={raw_scope!r}"
        )
    return parse_owner_scope(raw_scope, location=f"{operation}.scope")


__all__ = ["IMSetupDriver"]
