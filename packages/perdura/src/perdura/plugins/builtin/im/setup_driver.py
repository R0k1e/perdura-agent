"""The setup calls an Agent makes to connect one provider account.

A "round" is one wait with one clock, and the work of the call that asked for
it. The challenge round of ``begin`` and ``refresh`` ends when the session first
needs a person or ends. The settlement round of ``IMSetupHandle.settle()`` ends
when the session needs a follow-up browser confirmation or ends. A session
ending is a value the awaited Handle returns; only a cancel and a round running
out of time are not.

The session outlives its rounds. It has an Operation of its own, whose work
watches the provider from the start of its worker to its end. The account the
session makes is what completes that Operation, in one commit with the
account's configuration.

A round that is stopped, and the session's own work, stop the provider worker.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from functools import partial

import anyio
from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.handle_work import (
    HandleWork,
    HandleWorkCancellation,
    HandleWorkFailed,
    PreparedHandleWork,
)
from perdura.abi.execution.held_grant import HeldObservation, grant_held_resource
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import (
    IMSetupLifecycleSubmission,
    im_setup_lifecycle_id,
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
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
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
from perdura.plugins.builtin.im.execution_provider import IMExecutionContext
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from returns.result import Failure

_LIFECYCLE_OUTCOMES = {
    IMSetupSessionState.EXPIRED: OperationOutcome.TIMED_OUT,
    IMSetupSessionState.CANCELLED: OperationOutcome.CANCELLED,
}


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


class IMSetupDriver:
    """Start, refresh, await and cancel the provider sessions of a Context."""

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        # Structural session ownership and the current object resolver both
        # precede reservation, lifecycle admission and provider work. Begin,
        # refresh and settle return a Handle whose work the runtime bounds.
        return (
            kernel_op(
                IMOperation.SETUP_BEGIN.value,
                cls.begins_as_handle_work,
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
                cls.begins_as_handle_work,
                prepare=KernelPreparationBinding(cls.prepare_refresh, owner_type=cls),
                module=IM_MODULE_ROOT,
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                IMOperation.SETUP_SETTLE.value,
                cls.begins_as_handle_work,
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

    async def shutdown(self) -> None:
        """Nothing is held here: the runtime owns each round and each session."""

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
        return PreparedHandleWork(
            provider_input=request,
            begin=partial(self._begin, request),
            timeout_seconds=CHALLENGE_ROUND_TIMEOUT_SECONDS,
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
        return PreparedHandleWork(
            provider_input=intent,
            begin=partial(self._refresh, session_id),
            timeout_seconds=CHALLENGE_ROUND_TIMEOUT_SECONDS,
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
            _require_recorded_round(
                ctx,
                parsed.operation_id,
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
        status = _im_operations(ctx).get_setup_session(session_id)
        return PreparedHandleWork(
            provider_input=intent,
            begin=partial(self._settle, intent),
            timeout_seconds=settlement_round_timeout_seconds(
                status.expire_at, now=time.time()
            ),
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
        mismatch = "IM setup cancellation does not match its exact owned Handle"
        _require_recorded_round(
            ctx,
            intent.operation_id,
            session_id=intent.session_id,
            platform=parsed.platform if isinstance(parsed, SetupHandleWire) else None,
            name=parsed.name if isinstance(parsed, SetupHandleWire) else None,
            mismatch=mismatch,
        )
        if isinstance(parsed, SetupHandleWire):
            self._require_session_owner(intent.session_id, ctx)
            _require_live_session_identity(
                ctx,
                session_id=intent.session_id,
                platform=parsed.platform,
                name=parsed.name,
                mismatch=mismatch,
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

    async def begins_as_handle_work(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> JsonObject:
        raise RuntimeError("A setup round begins only as prepared work")

    async def _begin(
        self, request: IMSetupSessionStartRequest, ctx: StepKernelCtx
    ) -> HandleWork:
        """Open one session, start its provider worker, and wait for a challenge."""

        operations = _im_operations(ctx)
        if request.owner != IMProfileOwner.context(ctx.context_id):
            raise PermissionError(
                "Agent IM setup requires a profile owned by its own Context"
            )
        filled = filled_arguments()
        if filled is not None:
            request = request.model_copy(update={"fields": _fields(filled)})
        private_root = str(ctx.private_root)
        status = await operations.reserve_setup_session(
            request, owner_private_root=private_root
        )
        return await self._challenge(
            status,
            ctx,
            partial(operations.start_setup_session, owner_private_root=private_root),
        )

    async def _refresh(self, session_id: str, ctx: StepKernelCtx) -> HandleWork:
        """Start a new challenge on one ended session."""

        self._require_session_owner(session_id, ctx)
        operations = _im_operations(ctx)
        private_root = str(ctx.private_root)
        status = await operations.reserve_setup_refresh(
            session_id,
            IMProfileOwner.context(ctx.context_id),
            owner_private_root=private_root,
        )
        return await self._challenge(
            status,
            ctx,
            partial(operations.start_setup_refresh, owner_private_root=private_root),
        )

    async def _challenge(
        self,
        status: IMSetupSessionStatus,
        ctx: StepKernelCtx,
        start: Callable[[str, OperationId], Awaitable[IMSetupSessionStatus]],
    ) -> HandleWork:
        """Give a reserved session its own Operation, then start its worker."""

        operations = _im_operations(ctx)
        try:
            lifecycle_id = await require_run_owned_operations(ctx).im_setup.run(
                IMSetupLifecycleSubmission(
                    session_id=status.session_id,
                    platform=status.platform,
                    name=status.name,
                ),
                HandleWork(
                    handle={},
                    run=partial(_session_end, operations, status.session_id),
                    stopped=_lifecycle_error,
                ),
            )
            await start(status.session_id, lifecycle_id)
        except BaseException:
            await _stop_session(operations, status.session_id)
            raise
        return _round(
            operations,
            status,
            lambda current: round_is_complete(SetupRoundKind.CHALLENGE, current.state),
        )

    async def _settle(
        self, intent: SetupSettlementIntent, ctx: StepKernelCtx
    ) -> HandleWork:
        """Wait for a follow-up browser challenge or the final state."""

        self._require_session_owner(intent.session_id, ctx)
        operations = _im_operations(ctx)
        after = (
            None
            if intent.after_operation_id is None
            else _owned_operation_record(ctx, intent.after_operation_id)
        )
        return _round(
            operations,
            operations.get_setup_session(intent.session_id),
            lambda current: round_is_complete(
                SetupRoundKind.SETTLEMENT,
                current.state,
                new_browser_challenge=after is not None
                and _asks_again(current, after.result),
            ),
        )

    async def setup_cancel(
        self, intent: SetupCancelIntent, ctx: StepKernelCtx
    ) -> JsonObject:
        """Stop the Context's own onboarding session."""

        operations = require_run_owned_operations(ctx)
        if not isinstance(operations, HandleWorkCancellation):
            raise TypeError("Cancelling a setup requires its running effects")
        return {
            "ok": True,
            "cancelled": await operations.cancel_handle_work(intent.operation_id),
            "session_id": intent.session_id,
        }


def _round(
    operations: IMOperationPort,
    status: IMSetupSessionStatus,
    ends: Callable[[IMSetupSessionStatus], bool],
) -> HandleWork:
    """The wait for the next state of one session that ends a round."""

    details: JsonObject = {
        "session_id": status.session_id,
        "platform": status.platform,
        "name": status.name,
    }

    async def run() -> JsonObject:
        try:
            async for current in operations.watch_setup_session(status.session_id):
                if ends(current):
                    return im_setup_state_output(current)
        except asyncio.CancelledError:
            await _stop_session(operations, status.session_id)
            raise
        raise RuntimeError("The setup session stopped reporting before it ended")

    def stopped(outcome: OperationOutcome) -> SyscallError:
        timed_out = outcome is OperationOutcome.TIMED_OUT
        return _setup_error(
            outcome,
            "im_setup_round_timed_out" if timed_out else "im_setup_cancelled",
            "Setup session round ran out of time; the session was cancelled."
            if timed_out
            else "Setup session was cancelled.",
            details,
        )

    return HandleWork(handle=details, run=run, stopped=stopped)


async def _session_end(operations: IMOperationPort, session_id: str) -> JsonObject:
    """Watch one session to its end, inside the time its provider states.

    It never succeeds here: the configuration that holds the account records
    that end itself, and what this states then comes too late to matter.
    """

    try:
        async with asyncio.timeout(None) as bound:
            async for status in operations.watch_setup_session(session_id):
                if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
                    outcome = _LIFECYCLE_OUTCOMES.get(
                        status.state, OperationOutcome.FAILED
                    )
                    raise HandleWorkFailed(_lifecycle_error(outcome), outcome=outcome)
                challenge = status.browser_challenge
                if round_is_complete(SetupRoundKind.CHALLENGE, status.state) and (
                    bound.when() is None
                    or (challenge is not None and challenge.is_follow_up)
                ):
                    bound.reschedule(
                        asyncio.get_running_loop().time()
                        + settlement_round_timeout_seconds(
                            status.expire_at, now=time.time()
                        )
                    )
        raise RuntimeError("The setup session stopped reporting before it ended")
    except HandleWorkFailed:
        raise
    except TimeoutError:
        await _stop_session(operations, session_id)
        outcome = OperationOutcome.TIMED_OUT
        raise HandleWorkFailed(_lifecycle_error(outcome), outcome=outcome) from None
    except asyncio.CancelledError:
        await _stop_session(operations, session_id)
        raise
    except Exception as error:
        await _stop_session(operations, session_id)
        raise HandleWorkFailed(_lifecycle_error(OperationOutcome.FAILED)) from error


async def _stop_session(operations: IMOperationPort, session_id: str) -> None:
    """Stop the provider worker of one session and wait until it has left."""

    with anyio.CancelScope(shield=True):
        try:
            await operations.cancel_setup_session_and_wait(session_id)
        except Exception as error:
            logger.warning(
                "Failed to stop IM setup provider worker; session_id={} "
                "exception_type={}",
                session_id,
                type(error).__name__,
            )


def _asks_again(status: IMSetupSessionStatus, before: SyscallResult | None) -> bool:
    """Whether a follow-up challenge differs from the one the last round gave."""

    challenge = status.browser_challenge
    if challenge is None or not challenge.is_follow_up:
        return False
    value = None if before is None else before.value
    artifacts = value.get("artifacts") if isinstance(value, dict) else None
    return (
        not isinstance(value, dict)
        or value.get("recovery_code") != status.recovery_code
        or not isinstance(artifacts, dict)
        or artifacts.get("user_code") != challenge.user_code
    )


def _lifecycle_error(outcome: OperationOutcome) -> SyscallError:
    return _setup_error(
        outcome,
        f"im_setup_lifecycle_{outcome.value}",
        "IM setup did not commit its verified profile.",
        {},
    )


def _setup_error(
    outcome: OperationOutcome, code: str, summary: str, details: JsonObject
) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.TIMEOUT
        if outcome is OperationOutcome.TIMED_OUT
        else SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details=details,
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


def _require_recorded_round(
    ctx: StepKernelCtx,
    operation_id: OperationId,
    *,
    session_id: str,
    platform: str | None,
    name: str | None,
    mismatch: str,
) -> None:
    """Refuse a Handle whose own call was not a round of this session.

    A call that opened a session states it on the Operation of that session.
    """

    record = _owned_operation_record(ctx, operation_id)
    if str(record.request.name) != IMOperation.SETUP_SETTLE.value:
        record = _owned_operation_record(ctx, im_setup_lifecycle_id(operation_id))
    recorded = record.request.arguments
    if (
        not isinstance(recorded, dict)
        or recorded.get("session_id") != session_id
        or (platform is not None and recorded.get("platform") != platform)
        or (name is not None and recorded.get("name") != name)
    ):
        raise PermissionError(mismatch)


def _owned_operation_record(
    ctx: StepKernelCtx, operation_id: OperationId
) -> OperationRecord:
    record = require_run_owned_operations(ctx).handle_operation_record(operation_id)
    if record is None or record.context_id != ctx.context_id:
        raise PermissionError("IM setup operation access denied for this Context")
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
