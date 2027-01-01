"""Canonical named-provider syscall dispatcher."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext
from functools import partial

import anyio
from anyio.lowlevel import checkpoint_if_cancelled
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.effect_admission import PreparedEffectAdmission
from perdura.abi.execution.file_io import FileIORequest
from perdura.abi.execution.handle_work import (
    EffectDeparture,
    EffectEntry,
    HandleWork,
    HandleWorkResult,
    HandleWorkTimedOut,
    PreparedHandleWork,
)
from perdura.abi.execution.run_owned_operations import RunOwnedOperationContext
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import (
    SyscallBudget,
    SyscallCeiling,
    SyscallEnforcement,
    starting_under_the_syscall_ceiling,
    syscall_ceiling,
)
from perdura.abi.execution.verified_route import GrantedObject, admitted_scope
from perdura.abi.json import validate_json_value
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    PreparedEffectPort,
    effect_needs_its_code,
)
from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
    PluginContributionOwner,
    contribution_owner_chain,
    format_contribution_owner,
    format_contribution_owner_chain,
)
from perdura.abi.plugin.permission import (
    PermissionCancelledError,
    PermissionDeniedError,
    PermissionRequiredError,
)
from perdura.abi.plugin.resource_driver import DeviceCallable
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    bound_secret_arguments,
)
from perdura.abi.plugin.security import (
    SecretMaskedError,
    contains_secret_reference,
)
from perdura.kernel.config import SyscallLimitConfig
from perdura.kernel.vfs.policy.syscall_guard import KernelOperationTimeoutError


class _OperationLimit:
    def __init__(self, config: SyscallLimitConfig) -> None:
        self._window = config.window_secs
        self._rate = asyncio.Semaphore(config.rate) if config.rate else None
        self._slots = (
            asyncio.Semaphore(config.max_concurrent) if config.max_concurrent else None
        )

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[Callable[[], None] | None]:
        async with self._slots or nullcontext():
            rate = self._rate
            if rate is None:
                yield None
                return
            await rate.acquire()
            started = False

            def start_window() -> None:
                nonlocal started
                started = True
                loop = asyncio.get_running_loop()
                deadline = time.monotonic() + self._window

                def release_when_due() -> None:
                    # A loop timer can fire early at the clock's resolution.
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        loop.call_later(remaining, release_when_due)
                    else:
                        rate.release()

                loop.call_later(self._window, release_when_due)

            try:
                yield start_window
            finally:
                if not started:
                    rate.release()


class VFSDispatcher:
    """Route one canonical request to the nearest owner that provides it.

    Every operation belongs to the owner scope that contributed it, so one name
    may be provided once per owner and a request resolves along the Task -> Job
    -> Instance chain.
    """

    @classmethod
    def factory(
        cls, limits: Mapping[str, SyscallLimitConfig]
    ) -> Callable[[], VFSDispatcher]:
        """The Host's Context views share slots even when their providers differ."""
        slots = {name: _OperationLimit(config) for name, config in limits.items()}
        return partial(cls, slots)

    def __init__(self, limits: Mapping[str, _OperationLimit] | None = None) -> None:
        self._limits = limits or {}
        self._providers: dict[PluginContributionOwner, dict[str, DeviceCallable]] = {}
        self._operation_registrations: dict[
            PluginContributionOwner, dict[str, KernelOperationRegistration]
        ] = {}

    def register_kernel_op(
        self,
        registration: KernelOperationRegistration,
        *,
        owner: PluginContributionOwner,
    ) -> None:
        resource_type = registration.name
        self._require_available(resource_type, owner)
        self._providers.setdefault(owner, {})[resource_type] = registration.provider
        self._operation_registrations.setdefault(owner, {})[resource_type] = (
            registration
        )

    def register_kernel_ops(
        self,
        ops: tuple[KernelOperationRegistration, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None:
        names = tuple(operation.name for operation in ops)
        duplicates = tuple(
            sorted(name for name in frozenset(names) if names.count(name) > 1)
        )
        if duplicates:
            raise ValueError(
                "VFSDispatcher provider names must be unique within one atomic "
                f"registration; owner={format_contribution_owner(owner)!r} "
                f"duplicates={duplicates!r}"
            )
        for name in names:
            self._require_available(name, owner)
        for operation in ops:
            name = operation.name
            self._providers.setdefault(owner, {})[name] = operation.provider
            self._operation_registrations.setdefault(owner, {})[name] = operation

    def unregister_kernel_ops(
        self,
        resource_types: tuple[str, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None:
        for resource_type in resource_types:
            self._providers.get(owner, {}).pop(resource_type, None)
            self._operation_registrations.get(owner, {}).pop(resource_type, None)

    def has_provider(
        self,
        resource_type: str,
        *,
        owner: PluginContributionOwner,
    ) -> bool:
        return resource_type in self._providers.get(owner, {})

    def _require_available(self, name: str, owner: PluginContributionOwner) -> None:
        if name.strip() == "":
            raise ValueError("VFSDispatcher provider name must be non-empty")
        if self.has_provider(name, owner=owner):
            raise ValueError(
                "VFSDispatcher provider already registered; "
                f"name={name!r} owner={format_contribution_owner(owner)!r}"
            )

    def _resolve_operation(
        self,
        name: str,
        chain: ContributionOwnerChain,
    ) -> tuple[PluginContributionOwner, KernelOperationRegistration]:
        for owner in chain:
            registration = self._operation_registrations.get(owner, {}).get(name)
            if registration is not None:
                return owner, registration
        loaded = sorted(
            format_contribution_owner(owner) for owner in self._operation_registrations
        )
        raise KeyError(
            "VFSDispatcher.dispatch: no owner on the binding chain provides the "
            f"operation; name={name!r} "
            f"chain=[{format_contribution_owner_chain(chain)}] "
            f"loaded_owners={loaded!r}"
        )

    async def dispatch(
        self,
        request: SyscallRequest,
        ctx: StepKernelCtx,
        entry: EffectEntry | None = None,
    ) -> SyscallResult:
        name = str(request.name)
        if name == "file.python_io":
            io_request = FileIORequest.model_validate(request.arguments)
            io_request = io_request.model_copy(
                update={
                    "requested_path": io_request.path,
                    "requested_destination": io_request.destination,
                }
            )
            request = request.model_copy(
                update={"arguments": io_request.model_dump(mode="json")}
            )
        _, declaration = self._resolve_operation(
            name,
            contribution_owner_chain(context_lineage=ctx.context_lineage),
        )
        if declaration.admission is not None:
            declaration.admission(ctx)
        if declaration.prepare is None:
            raise ValueError(f"Operation has no typed effect preparation: {name}")
        if not isinstance(request.arguments, dict):
            raise TypeError("Kernel effect arguments must be a JSON object")
        resolved: ResolvedSecretArguments | None = None
        if (
            request.tool_name is not None
            and isinstance(ctx, RunOwnedOperationContext)
            and contains_secret_reference(request.arguments)
        ):
            # The request is recorded with its references and has been
            # revalidated. The provider prepares and records it as recorded and
            # reads the filled copy only where it needs the value.
            resolved = await ctx.run_owned_operations.resolve_secret_inputs(
                request.tool_name, request.arguments
            )
        checked_denial = None
        while True:
            try:
                prepared = await declaration.prepare(request.arguments, ctx)
                break
            except PermissionCancelledError:
                raise
            except (PermissionRequiredError, PermissionDeniedError) as pending:
                if isinstance(pending, PermissionDeniedError):
                    if (
                        not pending.requirements
                        or checked_denial == pending.requirements
                    ):
                        raise
                    checked_denial = pending.requirements
                # Preparation has not entered the provider. Wait on the same
                # canonical admission, then prepare the original request from
                # current authority and target evidence. Business effects are
                # never replayed here.
                await ctx.require_permissions(
                    pending.requirements,
                    reason=f"Prepare the authorized effect for {name}",
                    disclosure=pending.disclosure,
                )
        try:
            limit = self._limits.get(name)
            async with (
                limit.hold() if limit is not None else nullcontext()
            ) as start_window:
                with bound_secret_arguments(resolved):
                    value = await self._call_masked(
                        request,
                        ctx,
                        declaration,
                        prepared,
                        resolved,
                        entry,
                        start_window,
                    )
                if isinstance(value, HandleWork):
                    if entry is None or not isinstance(prepared, PreparedHandleWork):
                        raise RuntimeError(
                            f"Handle work requires its prepared entry: {name}"
                        )
                    # Nothing awaits between the driver's return and the first
                    # step of `run`, so a cancel in between still reaches the
                    # cleanup of `run` and no work is left without an owner.
                    entry.hand_over(value)
                    value = await finished_work(value, prepared.timeout_seconds, entry)
                return _masked_result(value, resolved)
        finally:
            prepared.close()

    async def _call_masked(
        self,
        request: SyscallRequest,
        ctx: StepKernelCtx,
        declaration: KernelOperationRegistration,
        prepared: PreparedEffectPort,
        resolved: ResolvedSecretArguments | None,
        entry: EffectEntry | None,
        start_window: Callable[[], None] | None,
    ) -> SyscallResult | HandleWork:
        try:
            return await self._call_under_timeout(
                request, ctx, declaration, prepared, entry, start_window
            )
        except Exception as error:
            if resolved is None:
                raise
            raise SecretMaskedError(error, resolved.mask) from None

    async def _call_under_timeout(
        self,
        request: SyscallRequest,
        ctx: StepKernelCtx,
        declaration: KernelOperationRegistration,
        prepared: PreparedEffectPort,
        entry: EffectEntry | None,
        start_window: Callable[[], None] | None,
    ) -> SyscallResult | HandleWork:
        """Admit the effect and run its provider inside the call's limit.

        The one permission check of the call and the commit of its start share
        one admission hold, which ends before the provider. The limit is the
        Agent's `operation_timeout`, which bounds the admission too and counts
        again from the start, else the default its class declares, which bounds
        the provider alone: a loaded Host that admits a call late has not made
        that call slow. Work that
        states its own limit waits for its admission no longer than that, and
        has it whole once it started. A call cut after its start was committed
        may have acted; one cut before has not.
        """

        operation = str(request.name)
        work = prepared if isinstance(prepared, PreparedHandleWork) else None
        limit = None if work is None else work.timeout_seconds
        budget = SyscallBudget.of(
            ctx.deadline, declaration.ceiling, setting=ctx.settings.operation_timeout
        )
        if budget.refused:
            raise KernelOperationTimeoutError(
                operation, tool=request.tool_name, budget=budget, entered=False
            )

        reason = "\n".join(
            dict.fromkeys(
                (
                    f"Permission required for {operation}",
                    *(item.reason for item in prepared.target_evidence),
                )
            )
        )

        async def admit(claim: Callable[[], Awaitable[None]]) -> GrantedObject | None:
            if isinstance(ctx, PreparedEffectAdmission):
                return await ctx.admit_prepared_effect(
                    prepared.requirements,
                    reason=reason,
                    ownership=prepared.ownership,
                    disclosure=prepared.disclosure,
                    refusal_aliases=prepared.refusal_aliases,
                    display=prepared.display,
                    needs_its_code=effect_needs_its_code(prepared),
                    claim=claim,
                )
            await ctx.require_permissions(
                prepared.requirements,
                reason=reason,
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                refusal_aliases=prepared.refusal_aliases,
                display=prepared.display,
            )
            await claim()
            return None

        started = False

        async def start(work: PreparedHandleWork | None) -> None:
            nonlocal started
            # A call whose time is up is cut here, before its start is written.
            await checkpoint_if_cancelled()
            with starting_under_the_syscall_ceiling():
                if entry is not None:
                    await entry.start(work)
            if start_window is not None:
                start_window()
            started = True

        async def claim() -> None:
            if entry is not None and work is not None and work.queue is not None:
                await entry.queue(work)
            else:
                await start(work)

        async def depart() -> None:
            # Queued work waited since its admission: it leaves only under the
            # permissions in force now.
            if entry is not None:
                await admit(partial(start, None))

        async def within[Result](
            allowed: SyscallBudget, step: Callable[[], Awaitable[Result]]
        ) -> Result:
            entered_at = anyio.current_time()
            # `move_on_after`, not `fail_after`: a provider TimeoutError stays its
            # own error. Only this scope's expiry is the ceiling firing.
            with (
                anyio.move_on_after(allowed.allowed_seconds) as scope,
                syscall_ceiling(scope, allowed, entered_at=entered_at) as ceiling,
            ):
                return await step()
            raise KernelOperationTimeoutError(
                operation,
                tool=request.tool_name,
                # Read again: before the start, the code's own time may be what ended.
                budget=allowed
                if started
                else SyscallBudget.of(
                    ctx.deadline,
                    declaration.ceiling,
                    stated=limit,
                    setting=ctx.settings.operation_timeout,
                ),
                entered=started,
                elapsed_seconds=anyio.current_time() - entered_at,
                runtime_seconds=ceiling.excluded_seconds,
            )

        admission = partial(admit, claim)
        if limit is None and ctx.settings.operation_timeout is not None:

            async def step() -> SyscallResult | HandleWork:
                return await _invoke(prepared, ctx, await admission(), depart)
        else:
            # A default is for the provider: only what the code has left bounds
            # how late the Host may admit the call.
            admitting = SyscallBudget.of(
                ctx.deadline,
                SyscallCeiling.LOCAL if limit is None else declaration.ceiling,
                stated=limit,
            )
            granted = await within(admitting, admission)
            step = partial(_invoke, prepared, ctx, granted, depart)

        if declaration.enforcement is SyscallEnforcement.PROVIDER:
            return await step()
        return await within(budget, step)


async def _invoke(
    prepared: PreparedEffectPort,
    ctx: StepKernelCtx,
    granted: GrantedObject | None,
    depart: EffectDeparture,
) -> SyscallResult | HandleWork:
    with admitted_scope(granted):
        if isinstance(prepared, PreparedHandleWork):
            if prepared.begin is not None:
                return await prepared.begin(ctx)
            if prepared.queue is not None:
                return await prepared.queue(ctx, depart)
        return _provider_result(await prepared.invoke(ctx))


async def finished_work(
    work: HandleWork, seconds: float | None, entry: EffectEntry
) -> SyscallResult:
    """The result of handed-over work, inside the time its call allows."""

    limit = math.inf if seconds is None else seconds
    with anyio.move_on_after(limit):
        try:
            value = await work.run()
        except TimeoutError as error:
            # A limit inside the work, such as the one of a connection.
            raise _timed_out(work, None, entry) from error
        if isinstance(value, HandleWorkResult):
            if value.shell_execution is not None:
                entry.measured(value.shell_execution)
            if value.sources:
                entry.read_from(value.sources)
            value = value.value
        return _provider_result(value)
    raise _timed_out(work, limit, entry)


def _timed_out(
    work: HandleWork, seconds: float | None, entry: EffectEntry
) -> HandleWorkTimedOut:
    timed_out = OperationOutcome.TIMED_OUT
    return HandleWorkTimedOut(
        seconds,
        None if work.stopped is None else work.stopped(timed_out),
        certainty=entry.certainty(timed_out),
    )


def _provider_result(value: object) -> SyscallResult:
    if isinstance(value, SyscallResult):
        return value
    return SyscallResult(
        value=validate_json_value(
            value, location="VFSDispatcher.dispatch provider result"
        )
    )


def _masked_result(
    result: SyscallResult, resolved: ResolvedSecretArguments | None
) -> SyscallResult:
    if resolved is None:
        return result
    return SyscallResult(
        value=resolved.mask.json(result.value),
        committed_message_ids=result.committed_message_ids,
    )
